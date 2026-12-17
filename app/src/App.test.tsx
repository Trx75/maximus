import { describe, expect, it } from "vitest";
// The same file the window runs, read as text: `?raw` is Vite's own suffix, declared by the
// `vite/client` types this project already uses, and is how `lib/markdown.test.tsx` reads its own
// source for the same reason — a claim about the file rather than about one render of it.
import appSource from "./App.tsx?raw";
import { untippedControlsInSource } from "./lib/tipAudit";

/**
 * The banners App draws between the status bar and the transcript: a turn that failed, a conversation
 * that was closed, help that opened in a browser, a command that was refused. Each carries controls, and
 * each of those controls has to say what clearing it does — which is nothing at all to the thing it
 * reports.
 *
 * This is the one audit in the project that reads source instead of markup, and it is the weaker check
 * (`untippedControlsInSource` says why). App owns its reducer and opens the socket in an effect, so the
 * states that draw these banners are not states a test can seed; the markup gate cannot reach them.
 * What is reachable is the pairing that is visible in the file, and that is what is gated here.
 */
describe("the banners the window draws over the transcript", () => {
  it("wraps every control it draws in a bubble", () => {
    expect(untippedControlsInSource(appSource)).toEqual([]);
  });

  it("and the scan is looking at the controls it thinks it is", () => {
    // A gate that matches nothing passes for the wrong reason, so the six controls are named. If a
    // banner is rewritten and one of these ids goes, this fails and says which one to go and re-tip.
    // (ADR-191 moved this count from five to six: the save-dialog answer rides its own banner, and
    // its dismiss carries a bubble like every other one — the `untippedControlsInSource` scan above
    // proves that, and this roster names it so the count cannot drift silently.)
    for (const id of [
      "banner_retry",
      "banner_failure_dismiss",
      "banner_conversation_dismiss",
      "banner_help_dismiss",
      "banner_command_fault_dismiss",
      "banner_picture_saved_dismiss",
    ]) {
      expect(appSource).toContain(`tipId("${id}")`);
    }
    expect(appSource.match(/<button\b/g)).toHaveLength(6);
  });
});

/**
 * Drawer exclusivity and the close-time ask, read at the file rather than at a render (ADR-151).
 * App owns its reducer and opens the socket in a mounted-once effect, so a drawer switch or a
 * second hello are not states a test can mount — this is the same weaker check the banner audit
 * above declares. What it pins is the pairing the file promises: every drawer's open closes every
 * other drawer (a forgotten flag hides behind a render guard and resurrects unre-read when the
 * covering drawer closes), and the ask reads its two subjects live instead of from copies frozen
 * at raise time. Each scan fails loudly if the shape it reads has moved — a scan over a body it
 * cannot find is a failure, not a pass.
 */
describe("the drawers stay exclusive, and the ask follows its subject (ADR-151)", () => {
  // The roster must name EVERY drawer App keeps a flag for — the scan cannot pin a pairing it
  // does not know exists. It stayed at eight names when ADR-162 added the ninth: the scan was
  // green, and "every chip but Documents opens nothing once Documents has been opened" shipped
  // anyway. The person using the window caught it (ADR-166). A drawer added without a name here
  // is a drawer this test is blind to; when one lands, this list lands with it.
  // ADR-194 joined the twelfth name the row the drawer ships on — the 166/169 roster law, paid
  // twice already: a drawer missing here is a drawer this scan is blind to. ADR-202's jobs queue
  // is the thirteenth, joined on the same day it ships, and it is the drawer this law was written
  // for: a queue panel that resurrected a settings drawer on close is the same bug, seventeenth
  // time.
  const drawers = [
    "Settings", "Memory", "Dream", "Jobs", "Skills", "Servers", "About", "History", "Documents",
    "Map", "Security", "Queue",
  ] as const;

  it("closes every other drawer in the same callback that opens one", () => {
    for (const name of drawers) {
      const body = appSource.match(
        new RegExp(`const open${name} = useCallback\\(\\(\\) => \\{([\\s\\S]*?)\\n  \\}, \\[\\]\\);`),
      );
      expect(
        body,
        `open${name} does not have the shape this scan reads — re-read App.tsx and update the scan`,
      ).not.toBeNull();
      for (const other of drawers) {
        if (other === name) continue;
        expect(
          body![1],
          `open${name} leaves show${other} set, so closing ${name.toLowerCase()} brings ${other.toLowerCase()} back unasked and unre-read`,
        ).toContain(`setShow${other}(false)`);
      }
      expect(body![1], `open${name} no longer opens its own drawer`).toContain(`setShow${name}(true)`);
    }
  });

  it("opens settings through that rule, not a bare inline flag", () => {
    expect(appSource).toContain("onOpenSettings={openSettings}");
    expect(appSource).not.toContain("() => setShowSettings(true)");
  });

  it("re-asks for the history page it was showing on a second hello, not for page one", () => {
    expect(appSource).toContain('send({ type: "history.list", ...historyPageRef.current })');
  });

  // (ADR-194) The security journal is the second surface the hello does not carry and the bus does
  // not replay, and dropping it on a reconnect is the stale-GRANT guard — so the drawer-left-open
  // re-ask is not a nicety here, it is the panel getting its facts back.
  it("re-asks for the security page it was showing on a second hello, not for page one", () => {
    expect(appSource).toContain('send({ type: "security.list", ...securityPageRef.current })');
  });

  it("gates the security chip on the capability and opens it through the drawer rule", () => {
    expect(appSource).toContain(
      'canSeeSecurity={state.hello?.capabilities.includes("security") ?? false}',
    );
    expect(appSource).toContain("onOpenSecurity={openSecurity}");
  });

  it("keeps the security drawer keyed in the open-map the close-time ask reads", () => {
    expect(appSource).toContain("security: showSecurity,");
  });

  it("derives the ask's rows and visibility from live state, twice over", () => {
    // The effect reconciles the latch and the render guard decides visibility; both read the same
    // live triple, so the ask cannot paint a panel that closed or a waiting set that emptied.
    expect(appSource.match(/askGone\(closeAsk\.panel, openPanels, state\.settings\)/g)).toHaveLength(2);
    expect(appSource).toContain("rows={waitingRows(state.settings)}");
    // ...and the frozen copy is gone from the state, not shadowed beside a live one.
    expect(appSource).not.toContain("rows: waiting");
  });
});

/**
 * The tier picker's trip from a select on a tool row to the socket (ADR-157).
 *
 * The picker's own states are McpPanel's tests and the staging is the backend's; what lives in
 * this file and nowhere else is the pairing — the frame the select's change ultimately sends is
 * spelled with the protocol's field names and no others, and the panel is handed the handler, the
 * capability the hello carries, and the settings row the picker reads. A panel wired to a renamed
 * handler or a second-hand capability would still render a dropdown; only the frame that never
 * arrives would say otherwise, and that is the silent nothing this whole protocol refuses.
 */
describe("the tier picker's frame leaves the window whole (ADR-157)", () => {
  it("sends the classify frame with exactly the protocol's fields", () => {
    expect(appSource).toContain(
      'send({ type: "mcp.set_classify", server, tool, effect })',
    );
  });

  it("and hands the panel the handler, the capability, and the row a tier stages into", () => {
    expect(appSource).toContain("onSetClassify={setClassify}");
    expect(appSource).toContain("canClassify={canClassifyTools(state)}");
    expect(appSource).toContain('classifyRow={state.settings.find((row) => row.path === "mcp.classify") ?? null}');
  });
});

/**
 * The effort picker's patch from the composer's dropdown to the socket (ADR-201), mirroring ADR-157
 * one control over: the picker's own states are `Composer.test.tsx`'s and the landing of the value
 * is the settings service's tests; what lives in this file and nowhere else is the pairing — the
 * composer is handed the handler and the ONE row it derives value and options from, and the handler
 * patches exactly that row through the settings command and nothing else. A composer wired to a
 * second-hand list of words would render a fine-looking dropdown and move nothing; the frame that
 * never arrives is the silent nothing these two scans exist to refuse.
 */
describe("the effort picker's patch leaves the window whole (ADR-201)", () => {
  it("sends the settings frame naming exactly the row the picker reads", () => {
    expect(appSource).toContain('patchSettings({ "llm.reasoning_effort": value })');
  });

  it("and hands the composer the handler, the running value, and the schema's own options", () => {
    expect(appSource).toContain("onReasoningEffort={pickReasoningEffort}");
    expect(appSource).toContain(
      'state.settings.find((row) => row.path === "llm.reasoning_effort") ?? null;',
    );
    expect(appSource).toContain("reasoningEffort={reasoningEffort}");
    expect(appSource).toContain("reasoningOptions={reasoningEffortOptions}");
  });
});

/**
 * The queue's presses and their frames (ADR-202).
 *
 * The queue panel and the banner are each their own file's tests, and what becomes of a row is
 * the engine's law. What lives in this file and nowhere else is the pairing: the press under the
 * transcript sends exactly the frame the command model is named, the composer only grows that
 * button when this build's hello says a queue exists at all, the banner's "read it" rides the ONE
 * load path the History panel uses (a second way to load a conversation is a second way to get
 * it wrong), and dismissing an announcement is a reducer message rather than a command — the
 * popup is the window's, the record is the store's. Wired to renamed handlers, these controls
 * would still render beautifully; the silent nothing is the frame that never arrives, and these
 * scans exist to refuse it.
 */
describe("the queue's presses leave the window on their frames (ADR-202)", () => {
  it("sends exactly the four queue commands, words-only and id-named", () => {
    expect(appSource).toContain('send({ type: "queue.add", prompt: text })');
    expect(appSource).toContain('send({ type: "queue.list" })');
    expect(appSource).toContain('send({ type: "queue.cancel", queue_id: queueId })');
    expect(appSource).toContain('send({ type: "queue.remove", queue_id: queueId })');
  });

  it("grows the composer button only when this build has the queue surface", () => {
    expect(appSource).toContain("canQueue={queue !== null}");
  });

  it("loads a worker's exchange through the history path, banner and panel alike", () => {
    expect(appSource).toContain("onOpenConversation={loadConversation}");
    expect(appSource).toContain("onLoad={loadConversation}");
  });

  it("dismisses one announcement as a local message, never a command", () => {
    expect(appSource).toContain('dispatch({ type: "dismissQueueNotice", queue_id: queueId })');
    expect(appSource).not.toContain('type: "queue.dismiss"');
  });
});
