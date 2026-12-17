import { useEffect, useRef, useState } from "react";
import type { McpCatalogHit, SettingDescription, ToolEffect } from "../lib/protocol";
import type {
  DelegationView,
  McpCatalogHeld,
  McpPanelView,
  McpServerView,
  McpToolRowView,
} from "../state/reducer";
import { Tipped, tipId } from "./InfoTip";

/** What the local add form sends. Mirrors the `mcp.add` command, not a local record. */
export interface ServerDraft {
  name: string;
  command: string;
  args: string[];
  env: Record<string, string>;
  note: string;
}

/**
 * What the streamable-http add form sends (ADR-133) — the same command, the other half of it.
 *
 * A separate type rather than two more optional fields on `ServerDraft`, because the two forms are
 * mutually exclusive in the one place that matters: the backend refuses a remote add that carries a
 * command and a local add that carries a url. A draft that could hold both would be a type that
 * permits a state the server answers with a refusal.
 */
export interface RemoteDraft {
  name: string;
  url: string;
  headers: Record<string, string>;
  note: string;
}

/**
 * What `mcp.install_bundle` names as the source (ADR-154): the download a search hit carried, or
 * a local `.mcpb` the person chose.
 *
 * A union and not one object of optionals, for the `RemoteDraft` reason one field over: exactly
 * one half is legal — the backend's validator (`events.py::_one_source`) refuses a frame that
 * names both a path and a url, or neither — and a type that could hold both would permit a state
 * the server answers with a refusal.
 */
export type BundleSource = { url: string; sha256: string } | { path: string };

/**
 * Whether this keystroke is still being held by an input method, and so is not the Enter it looks like.
 *
 * The registry box sits inside a `<form>`, so the Enter that commits a word an East Asian input
 * method has been composing is not just a keystroke this page could decline to act on — it is the
 * browser's implicit submit, and the half-composed fragment went out to
 * registry.modelcontextprotocol.io. `isComposing` is the modern flag; `229` is the fallback for an
 * engine that sets no flag and reports every held keystroke under that one code. The same three-line
 * guard is written in `Composer.tsx` and `MemoryPanel.tsx` at their Enter sites — three copies
 * because there is no shared module these three may add to, and each copy points at the others.
 */
export function imeComposing(event: {
  nativeEvent: { isComposing?: boolean };
  keyCode: number;
}): boolean {
  return event.nativeEvent.isComposing === true || event.keyCode === 229;
}

interface Props {
  /** Null when this build has no server panel at all — see `deriveMcp`. */
  panel: McpPanelView | null;
  /**
   * The delegated worker this build resolved, if it was asked for one (ADR-028). Null means this
   * process has no worker layer at all, which is the normal case and why nothing is drawn.
   *
   * The row itself already says where the worker runs; this line is the only place the *bounds* are
   * readable — how many delegations one answer may make, how long each may run, how much of its
   * reply the model is allowed to read — and those are the numbers a person needs before they
   * approve a call whose whole effect is "run a program somewhere else".
   */
  delegation: DelegationView | null;
  online: boolean;
  /**
   * Whether this backend keeps definitions of its own (`hello.capabilities` carries `mcp`).
   * A build that only inherited another tool's servers has a full list and nowhere to write, so
   * the form is not drawn over it — a form that answers nothing is worse than no form.
   */
  canAdd: boolean;
  /**
   * Whether this backend can search the public MCP registry (`hello.capabilities` carries
   * `mcp.registry`) — a second capability than `canAdd`, because a build can have a definitions
   * file and still have no lookup wired in (ADR-082). The search box is drawn only when both hold:
   * a result has to have a form it can be handed to, and a box that answers nothing is worse than
   * no box.
   */
  canSearch: boolean;
  /**
   * Whether this build can take a whole `.mcpb` bundle file and make a row out of it
   * (`hello.capabilities` carries `mcp.bundles`) — a third capability, answered by a third thing:
   * the process has a definitions file to write the landed row into **and** a directory to unpack
   * the bundle into (ADR-154). The *install from file* control is drawn on this alone — a bundle
   * the person downloaded reaches the panel as easily as a search hit's, so a build with no
   * registry lookup still gets a control that answers. The *install bundle* chip on a search hit
   * needs this capability and the search together: without the search there is no hit to put a
   * chip on.
   */
  canBundles: boolean;
  onAdd: (draft: ServerDraft) => void;
  /**
   * The other half of the same command (ADR-133): a server this build dials rather than starts.
   *
   * A second callback and not a wider `ServerDraft`, because the two forms cannot both be filled —
   * the backend refuses a remote add carrying a command and a local add carrying a url — and one
   * prop per form is what keeps that visible at the call site.
   */
  onAddRemote: (draft: RemoteDraft) => void;
  /**
   * Install one bundle (ADR-154). The panel hands over *which source*, and only ever one it
   * rendered: a search hit's own url and digest, or a path the picker reported. The frame spells
   * exactly one of the two — the union is that rule spelled in types — and what the unpacker makes
   * of the file is not this panel's to claim or to pre-judge.
   */
  onInstallBundle: (source: BundleSource) => void;
  /** Ask the registry for servers matching one phrase. Nothing is installed by this (ADR-082). */
  onSearch: (query: string) => void;
  onRemove: (name: string) => void;
  /**
   * Ask whether one row has a newer release than it runs, and take it if there is (ADR-088). What
   * "take it" may be is decided by the backend, per row, and the row says so in its answer: a pin
   * moved in this app's own file, or an install into the package tree the built-in browser row was
   * read out of. The control is drawn only where `entry.updatable` says the backend would act.
   */
  onUpdate: (name: string) => void;
  /** Forget the update answer on screen. Nothing on the server is undone by it. */
  onDismissUpdate: () => void;
  onSetEnabled: (name: string, enabled: boolean) => void;
  /**
   * Let one server act while the person is watching, or take that back (ADR-092).
   *
   * The "Head" switch beside a row's enable switch. It is not drawn on the rows that *are* the
   * surfaces head mode means — the browser window and any server acting on the desktop — because
   * a switch that could turn those off while you watch would contradict the chip beside it.
   */
  onSetHead: (name: string, allowed: boolean) => void;
  /**
   * Say how often one row's server may be called (ADR-091): a cap on calls in flight, and the floor
   * in **milliseconds** between the moments two calls may start. Both zero mean unlimited.
   *
   * One call for both numbers, because they are one row's two boxes and one write to one file — a
   * pair sent separately could land half-changed. Owned rows only; the backend refuses a row it did
   * not write, and the row repaints to what is on disk either way.
   */
  onSetLimits: (name: string, maxConcurrent: number, minGapMs: number) => void;
  /**
   * Take a row this build assembled itself out of this list, or put it back (ADR-081). Separate
   * from `onRemove` because the two remove different things: that one deletes a definition this
   * app wrote, and this one records a decision about a command line this build assembles at
   * startup, which has no definition to delete.
   */
  onSetDismissed: (name: string, dismissed: boolean) => void;
  /** One advertised tool, by the name the server advertises it under (ADR-068). */
  onSetTool: (server: string, tool: string, enabled: boolean) => void;
  /**
   * Ask that one code-execution tool be allowed, or take that back (ADR-108).
   *
   * The row's own **allow** button, which exists because the sentence beside it used to name two
   * configuration keys and the button wrote neither. One click, and the click is recoverable before
   * it ever takes effect: both keys are restart-required, so the pair is staged and this process
   * goes on refusing the tool until the assistant restarts. There is no "apply now" to ask for —
   * that is the standing rule about a page widening the permission table of the process serving it,
   * not a limitation this panel can work around.
   */
  onGrantTool: (server: string, tool: string, granted: boolean) => void;
  /**
   * Ask that one advertised tool be classified at one tier, or take that line back out (ADR-157).
   *
   * The picker beside the row. It writes a tier rather than a yes/no because the tier is what every
   * call to that tool is decided against — and because the panel's own **allow** button already
   * answers a different question, the one about permission; the two compose rather than overlap.
   * The write is staged: the row it classifies keeps its refusal in this session, and the sentence
   * under the picker says so.
   */
  onSetClassify: (server: string, tool: string, effect: ToolEffect | null) => void;
  /**
   * Whether this build accepts a tier write at all (`hello.capabilities`' `mcp.classify`).
   *
   * A backend that cannot stage a classification answers the command with a refusal, so the picker
   * is not drawn — a dropdown that can only ever produce "this build has no settings service" is
   * the control this panel's history keeps removing.
   */
  canClassify: boolean;
  /**
   * The settings row for `[mcp].classify` (ADR-051, ADR-157).
   *
   * Its value is a mapping — tool keys to tier values — and it carries the same two halves as the
   * grant rows: the table this process builds its tool list from, and the table the next launch
   * would build from. The picker reads both rather than remembering what it last wrote, because a
   * restart, a second window, or a hand edit all move the answer and only the settings frame knows.
   */
  classifyRow: SettingDescription | null;
  /**
   * The settings rows for the two lists a grant writes (ADR-051).
   *
   * The panel cannot say which of its four sentences a code-execution row is in — not granted, saved
   * and waiting, in force, or in force with its removal saved — without the value this process runs
   * with and the value the next launch would use. Those are the row's two fields, and they come from
   * the backend rather than from this page remembering what it last clicked: a second window, or a
   * restart, or someone editing the file by hand all move the answer, and only the settings frame
   * knows about any of them. Null means this build sent no such row, which is what greys the control
   * out.
   */
  registerRow: SettingDescription | null;
  allowRow: SettingDescription | null;
  /** A restart this window asked for is in flight, so the row's "restart now" waits. */
  restarting: boolean;
  /** Restart the assistant so a staged grant takes effect — the settings panel's own command. */
  onRestart: () => void;
  onRefresh: () => void;
  onDismissNotice: () => void;
  onClose: () => void;
}

/**
 * The backend's own name rule, mirrored for a hint rather than as a second authority.
 *
 * A name becomes part of the tool name the model sees (`<server>_<remote>`), so an uppercase
 * letter or a space would produce a tool nobody can reason about. The store still refuses it;
 * this only says so before the round trip.
 */
const NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/;

/**
 * The name's character rule, spelled out once (ADR-191, the person's 2026-11-15 ask: an input
 * that only takes lowercase says so). The tooltip that teaches the rule and the popup that
 * reports it broken quote the same string, so the rule taught and the rule broken cannot end
 * up worded differently.
 */
const NAME_RULE =
  "lowercase letters, digits, dash or underscore, starting with a letter or digit, and at most 64 of them";

/** Why a name is the one field here that cannot be reused, asked the same way by both add forms. */
const NAME_TIP =
  "The name the permission rules are written against, so it is the one thing here that must not be " +
  "reused: a rule that allows “filesystem” allows whatever is called filesystem next time. It is " +
  "also the id the list and the approval card show, which is why a name already taken is refused, " +
  `not renamed. One character rule rides with it: it must be ${NAME_RULE} — those characters go ` +
  "straight into the tool name the model reads.";

/** Which of the two add forms a click belongs to. The backend's two spellings, in the panel's words. */
type FormHalf = "local" | "remote";

/** The one question that decides which form a hit, a copied row or a submit belongs to (ADR-133). */
function isRemote(transport: string | undefined): boolean {
  // `undefined` is a frame from a backend older than the second transport, which could only ever
  // have drawn a row this app starts — so the local reading, and not a third state.
  return transport === "streamable-http";
}

/**
 * The nearest name to this one that the rule above takes, used when a read-only row is copied.
 *
 * The same fold the backend already applies to a name it did not choose: `mcp/catalog.py`'s
 * `server_name_for` slugs a registry entry's tail to `own.py`'s `_NAME` — lower-case, runs of anything
 * else to a single dash, cut to 64, no dash or underscore at either end. This is that, for the other
 * name this panel can be handed: the key another tool's configuration file used.
 *
 * An empty result is left empty rather than invented. A row whose key was all punctuation has no
 * readable name hiding inside it, and a name the person typed is a name they will recognise next
 * month; the add button stays greyed until there is one in the box.
 */
export function copyableName(name: string): string {
  const trimmed = name.trim().toLowerCase();
  const slug = trimmed
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^[-_]+|[-_]+$/g, "")
    .slice(0, 64);
  return slug.replace(/^[-_]+|[-_]+$/g, "");
}

/** The name rule, written once and asked by both add forms; the popup speaks `NAME_RULE` itself. */
function nameProblemFor(value: string): string {
  return value.trim() !== "" && !NAME_PATTERN.test(value.trim()) ? NAME_RULE : "";
}

/**
 * One `KEY=value` box, split the way both boxes are split — the environment box since ADR-036 and
 * the request-header box since ADR-133.
 *
 * A line with no `=` is skipped rather than guessed at, and the value is everything after the
 * *first* `=`: a token with an `=` inside it is ordinary, and cutting at the last one would move it
 * into the name. The backend re-checks every name against its own pattern; this only decides what
 * reaches it.
 */
function pairsFrom(text: string): Record<string, string> {
  const pairs: Record<string, string> = {};
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const split = trimmed.indexOf("=");
    if (split <= 0) continue;
    pairs[trimmed.slice(0, split).trim()] = trimmed.slice(split + 1).trim();
  }
  return pairs;
}

/**
 * Why a `KEY=value` box cannot be sent yet, or `""` when it can.
 *
 * A line with no `=` is a line whose name is not known, and inventing one would write a key nobody
 * typed. That is the only check the page makes; what a name or a value may *contain* is the
 * backend's rule, and its refusal comes back as a sentence rather than as a greyed button.
 */
function pairsProblem(text: string): string {
  return text
    .split(/\r?\n/)
    .some((line) => line.trim() !== "" && !line.includes("="))
    ? "every line needs an ="
    : "";
}

/**
 * The tool servers this build knows about, and the way to add one (ADR-036).
 *
 * Eight rules the panel has to keep honest:
 *
 * * **Who wrote the command line is the organising fact.** An entry Maximus owns is editable; one
 *   found in another tool's configuration is listed read-only, because Maximus reads that file and
 *   never writes it. Hiding the read-only ones would make "why is there no browser" unanswerable;
 *   making them editable would be editing someone's configuration through a UI that never
 *   mentioned it.
 * * **Read-only is not the same as switched-off-and-out-of-reach.** Every row this list carries
 *   gets its enable/disable switch, including the browser this build assembled and the servers it
 *   only inherited. What differs is where the decision is written: in the declaring file for an
 *   entry this build owns, in this app's own file as a name it refuses to start for every other.
 *   A row a person can read but cannot act on is a row that gets worked around.
 * * **Nothing is claimed locally.** Every control sends a command and waits for `mcp.servers`.
 *   An optimistic row would show a server the backend may have refused to start.
 * * **"Saved" and "running" are different words.** `applied` says which one happened, and a
 *   definition that was written but not started says so rather than appearing as a success.
 * * **A server is not one decision.** Every tool a connected server advertised gets its own
 *   switch, and the ones this build refuses are listed with the reason beside them (ADR-068). The
 *   switch only ever narrows what the model may ask for, and a row that would do nothing is said
 *   so before it is clicked.
 * * **A search is not an install** (ADR-082). The registry box hands a command line — or, since
 *   ADR-133, an address — to one of the two forms below, and scrolls that form into view; the
 *   person reads it and presses the same *add server* control they would have used to type it out.
 *   Nothing learned from the registry gets to skip the pin rule, the name rule or the
 *   classification table, and the result row says what it cannot promise: a third-party server that
 *   starts and advertises tools offers none of them until each name has been classified.
 * * **A row leaves the list only where leaving it is a real thing to do.** A definition this app
 *   wrote is removed by deleting it. The browser server this build assembled has no definition to
 *   delete, so its remove records that this build stops assembling that command line and stops
 *   listing the row, and the line under the list names what was taken out with the one control
 *   that puts it back (ADR-081). A row found in another tool's configuration gets neither: the
 *   declaration is a fact about that other tool, and this list is the only place it is visible.
 * * **An update is a version, never a new server** (ADR-088). The control sits on a row that already
 *   exists and asks one question of the package index that owns that row's pin. What it may change is
 *   two things and no more: one version tag in a definition this app wrote, or the files behind the
 *   built-in browser row's own entry point. The command line, the name, the environment and the tool
 *   vetoes stay where they are, a row found in another tool's configuration is refused rather than
 *   rewritten, and the answer is printed on the row it describes — including the times it is
 *   "nothing was newer" and "this build would not do that", which are most of what the control can
 *   honestly say on a machine that has not changed.
 */
export function McpPanel({
  panel,
  delegation,
  online,
  canAdd,
  canSearch,
  canBundles,
  onAdd,
  onAddRemote,
  onInstallBundle,
  onSearch,
  onRemove,
  onUpdate,
  onDismissUpdate,
  onSetEnabled,
  onSetHead,
  onSetLimits,
  onSetDismissed,
  onSetTool,
  onGrantTool,
  onSetClassify,
  canClassify,
  classifyRow,
  registerRow,
  allowRow,
  restarting,
  onRestart,
  onRefresh,
  onDismissNotice,
  onClose,
}: Props) {
  const [draft, setDraft] = useState<ServerDraft>({
    name: "",
    command: "",
    args: [],
    env: {},
    note: "",
  });
  /** The local form's two text areas' raw text, kept as typed: splitting happens on send. */
  const [argsText, setArgsText] = useState("");
  const [envText, setEnvText] = useState("");
  /** The streamable-http form's draft (ADR-133), kept apart from the local one — see `RemoteDraft`. */
  const [remote, setRemote] = useState<RemoteDraft>({ name: "", url: "", headers: {}, note: "" });
  /** The headers box, kept as typed: splitting happens on send, exactly as `envText` does. */
  const [headersText, setHeadersText] = useState("");
  const [armed, setArmed] = useState<string | null>(null);
  /**
   * Which server's tool list is open. One at a time, and collapsed by default: a desktop server
   * advertises twenty-odd tools, and twenty-odd switches above the fold would bury the row that
   * starts and stops the server itself.
   */
  const [openTools, setOpenTools] = useState<string | null>(null);
  /**
   * The phrase typed into the registry box (ADR-082).
   *
   * Held in the component and not in the store: it is not a record of anything, and the answer to
   * it is. The store keeps the frame — including the phrase it was answered for — which is why the
   * results can name what they are results *of* after a panel close and reopen, while the box itself
   * starts empty again.
   */
  const [query, setQuery] = useState("");
  /**
   * Which registry hit was last handed to a form, by the registry's own name (ADR-082).
   *
   * The form is the thing that changes, and it is below the fold of a panel that lists a dozen
   * servers. Saying so on the row that was pressed is how the panel admits which row it filled —
   * and without claiming the server was added, which it was not.
   *
   * What used to go with that sentence was a refusal to move: the panel would not "scroll someone's
   * view out from under them". That reasoning was retired on 2026-11-01 at the author's request — a
   * form below the fold is a form nobody sees filled, and the click that filled it is exactly the
   * moment they want to be looking at it. The badge stays, because after the scroll the row that
   * was pressed is off the top of the view and the badge is what says which one it was.
   */
  const [used, setUsed] = useState<string | null>(null);
  /**
   * Which of the two forms a `use this` just filled, and so which one to bring into view (ADR-133).
   *
   * Read and cleared by the effect below: the scroll is one request per click and not a standing
   * property of the panel, so a repaint for an unrelated reason — a server connecting, a search
   * landing — cannot move the view again underneath someone who has started reading the form.
   */
  const [scrollTo, setScrollTo] = useState<FormHalf | null>(null);
  /**
   * The last install-from-file attempt this panel could not send, in the sentence that says why
   * (ADR-154). Held in the component and not in the store because it is not an answer from the
   * backend — no frame was sent — and no other window has anything to show about it. A pick that
   * clears it is a pick this window could locate; the line is replaced, never stacked, because two
   * attempts that both failed say the same thing once.
   */
  const [bundleProblem, setBundleProblem] = useState("");
  const localFormRef = useRef<HTMLFormElement | null>(null);
  const remoteFormRef = useRef<HTMLFormElement | null>(null);
  /** The hidden `.mcpb` picker, pressed by the header's install-from-file button. */
  const bundlePicker = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (scrollTo === null) return;
    const node = scrollTo === "remote" ? remoteFormRef.current : localFormRef.current;
    // The panel scrolls in its own box (`.servers` is `overflow-y: auto`), so this moves the list
    // inside the panel rather than the window. The method is asked for before it is called: this
    // panel's tests render it to a string, where no effect runs at all, and a DOM with no layout
    // can carry the element without carrying a scroll.
    if (node !== null && typeof node.scrollIntoView === "function") {
      node.scrollIntoView({ block: "start", behavior: "smooth" });
    }
    setScrollTo(null);
  }, [scrollTo]);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // A field being edited swallows Escape to abandon the edit; only an Escape that reaches
      // the panel itself closes it. Same rule as the settings drawer. The registry box counts as
      // one of those fields now: a half-typed search phrase abandoned by an Escape that closes the
      // whole drawer is a worse edit than the one the key was asked to cancel.
      const target = event.target;
      const inField =
        target instanceof HTMLElement &&
        target.closest(".server-form, .registry-search") !== null;
      if (event.key === "Escape" && !inField) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  function submit() {
    const env = pairsFrom(envText);
    onAdd({
      name: draft.name.trim(),
      command: draft.command.trim(),
      args: argsText.split(/\s+/).filter(Boolean),
      env,
      note: draft.note.trim(),
    });
    // The form is cleared before the answer arrives, and the answer is what repaints the list.
    // Keeping the text would let a refused definition look like it was still being edited into
    // something the panel had already rejected.
    setDraft({ name: "", command: "", args: [], env: {}, note: "" });
    setArgsText("");
    setEnvText("");
    setArmed(null);
  }

  /**
   * Send the streamable-http form (ADR-133).
   *
   * The same shape as `submit` and the same promise: nothing is claimed locally, and the list is
   * repainted from what the process reports. The headers box is cleared with the rest for a reason
   * the environment box has always had and this one has more sharply — a token left sitting in a box
   * after the backend refused the row reads like a value that was saved.
   */
  function submitRemote() {
    onAddRemote({
      name: remote.name.trim(),
      url: remote.url.trim(),
      headers: pairsFrom(headersText),
      note: remote.note.trim(),
    });
    setRemote({ name: "", url: "", headers: {}, note: "" });
    setHeadersText("");
    setArmed(null);
  }

  /**
   * Fill the form from a definition this build can see but not edit, so it can be pinned.
   *
   * The name is the one field not copied verbatim, and it has to be. A discovered row carries whatever
   * key the other tool's file happened to use — `Playwright MCP`, `Filesystem`, a dotted name — and
   * that key never had to be a name this backend would accept, because it was never going to become a
   * tool name here. Copying it as it stands fills the box with something the add form then refuses, so
   * the press that promised "a definition this app wrote" leaves a greyed submit button and a name to
   * invent. `copyableName` bends it into the rule instead, and the result sits in the box where it can
   * be read and changed.
   */
  function copy(entry: McpServerView) {
    // A remote row goes to the remote form, which is the only one with a box its address fits
    // (ADR-133). Filling the local form instead would put an empty command box in front of someone
    // who had just pressed a button that said "a definition this app wrote".
    if (isRemote(entry.transport)) {
      setRemote({
        name: copyableName(entry.name),
        url: entry.url,
        headers: {},
        note: entry.note,
      });
      setHeadersText("");
      setArmed(null);
      setScrollTo("remote");
      return;
    }
    setDraft({
      name: copyableName(entry.name),
      command: entry.command,
      args: entry.args,
      env: {},
      note: entry.note,
    });
    setArgsText(entry.args.join(" "));
    setEnvText("");
    setArmed(null);
    setScrollTo("local");
  }

  /**
   * Hand one registry hit to one of the two forms (ADR-082, second half added by ADR-133).
   *
   * Which form is decided by the hit's own transport: a package entry fills the local one with the
   * publisher's command line, a remote entry fills the other with the address the registry says it
   * serves. Both then scroll their form into view, because the form is below the fold of a panel
   * that lists a dozen servers and a fill nobody sees is a fill that gets missed.
   *
   * Neither fills a secret. The local form gets no environment *value* — the registry names the
   * variables a package asks for, and this build has no business inventing a token, least of all
   * from a `default` that arrived over the network — and the remote form gets no header at all,
   * because a registry entry does not say which header its endpoint wants. That is what the hit's
   * own `needs` line is for: it says only you can fill this in.
   */
  function fillFrom(hit: McpCatalogHit) {
    if (isRemote(hit.transport)) {
      setRemote({ name: hit.server_name, url: hit.url, headers: {}, note: hit.note });
      setHeadersText("");
      setArmed(null);
      setUsed(catalogKey(hit));
      setScrollTo("remote");
      return;
    }
    setDraft({
      name: hit.server_name,
      command: hit.command,
      args: hit.args,
      env: {},
      note: hit.note,
    });
    setArgsText(hit.args.join(" "));
    setEnvText("");
    setArmed(null);
    setUsed(catalogKey(hit));
    setScrollTo("local");
  }

  function search() {
    const term = query.trim();
    if (term === "") return;
    setUsed(null);
    onSearch(term);
  }

  const nameProblem = nameProblemFor(draft.name);
  const remoteNameProblem = nameProblemFor(remote.name);
  // Named so a broken line can be *shown* and not only gated: the button has been greyed by
  // this all along, silent (ADR-191).
  const envProblem = pairsProblem(envText);
  const headersProblem = pairsProblem(headersText);
  const canSubmit =
    online &&
    draft.name.trim() !== "" &&
    draft.command.trim() !== "" &&
    nameProblem === "" &&
    envProblem === "";
  /**
   * What the streamable-http form will let you send (ADR-133).
   *
   * The address is checked here only for being *there*. Everything about what it means — cleartext
   * to a machine that is not this one, a credential written inside the address, a scheme this build
   * does not speak — is refused by the backend's own rule, twice, and the sentence it answers with
   * is the same one the definitions file gets for the same hand-written row. A second URL parser
   * here would be a second rule that could disagree with the first.
   */
  const canSubmitRemote =
    online &&
    remote.name.trim() !== "" &&
    remote.url.trim() !== "" &&
    remoteNameProblem === "" &&
    headersProblem === "";

  return (
    <aside className="servers" aria-label="tool servers">
      <header>
        <h2>Tool servers</h2>
        <div className="servers-actions">
          <Tipped
            id={tipId("servers_refresh")}
            place="below-left"
            text={
              "Asks the process what tool servers it has now and repaints this list with the answer — " +
              "the only way a server started outside this window appears here. Nothing is started or " +
              "stopped by the read."
            }
          >
            <button
              type="button"
              onClick={onRefresh}
              disabled={!online}
              aria-label="refresh servers"
            >
              refresh
            </button>
          </Tipped>
          {/*
           * Gated on `canBundles` alone, and deliberately not on the search: the backend sends
           * `mcp.bundles` without `mcp.registry` precisely because a bundle the person already has
           * answers as well as one the registry points at (ADR-154). A control that hides itself on
           * a build with no search would be a control that answers nothing pretending to be one.
           */}
          {canBundles ? (
            <Tipped id={tipId("servers_install_file")} place="below-left" text={INSTALL_FILE_TEXT}>
              <button
                type="button"
                onClick={() => bundlePicker.current?.click()}
                disabled={!online}
                aria-label="install a bundle from a file"
              >
                install from file…
              </button>
            </Tipped>
          ) : null}
          <Tipped
            id={tipId("servers_close")}
            place="below-left"
            text={
              "Closes this panel. Nothing is changed by closing it: what was added stays added and " +
              "what was turned off stays off. A definition typed but not submitted is the only thing " +
              "this discards."
            }
          >
            <button type="button" onClick={onClose} aria-label="close tool servers">
              close
            </button>
          </Tipped>
        </div>
      </header>

      {!online ? (
        <p className="settings-note">
          Not connected to a backend, so there is nothing live to read or change.
        </p>
      ) : null}

      {/*
       * The picker itself, kept in the layout and clipped exactly like `Composer.tsx`'s: a control
       * that is not in the tree is a control the tip audit cannot see and a screen reader cannot
       * land on, and it is out of the tab order because the button above is the thing a person
       * presses. Unlike the composer's, this one filters to `.mcpb` — the only extension the
       * install will take — which the picker supports as a plain `accept`. And unlike the
       * composer's, this one has to learn *where the file came from*: the install command names
       * the bundle by path, and this window's own webview reports name, size and bytes and never a
       * path. So the handler reads the location from the non-standard `path` property that webview
       * bridges expose for exactly this case, and where none is reported it refuses to send a bare
       * file name — the backend would resolve that against *its* working directory, not the
       * folder the person chose from, which is how an install ends up opening the wrong file. The
       * refusal says so here instead, in the panel's own sentence.
       */}
      {canBundles ? (
        <Tipped id={tipId("servers_bundle_file")} place="above-left" text={BUNDLE_PICKER_TEXT}>
          <input
            ref={bundlePicker}
            type="file"
            accept=".mcpb"
            tabIndex={-1}
            className="servers-file"
            onChange={(event) => {
              const chosen = event.target.files?.[0];
              // Reset before reading anything else, the composer's reason: an input that still
              // holds the previous selection reports no change, and re-choosing the same file
              // after a refusal has to be a second attempt and not nothing.
              event.target.value = "";
              // A cancelled picker reports no file at all. Nothing was chosen, so nothing is sent,
              // and no sentence is written — a cancel is not an error.
              if (chosen === undefined) return;
              const path = bundlePath(chosen);
              if (path === "") {
                setBundleProblem(BUNDLE_NO_PATH_TEXT);
                return;
              }
              setBundleProblem("");
              onInstallBundle({ path });
            }}
          />
        </Tipped>
      ) : null}

      {bundleProblem !== "" ? <p className="tool-problem">{bundleProblem}</p> : null}

      {panel?.notice ? <Notice notice={panel.notice} onDismiss={onDismissNotice} /> : null}

      {panel === null ? (
        <p className="settings-note">
          This backend did not report a tool-server panel. It is older than this build of the UI.
        </p>
      ) : panel.problems.length > 0 ? (
        <ul className="tool-problems">
          {panel.problems.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      ) : null}

      {panel ? (
        <section>
          <h3>
            {panel.servers.length} server{panel.servers.length === 1 ? "" : "s"} ·{" "}
            {panel.owned} defined here
          </h3>

          {panel.servers.length === 0 ? (
            <p className="settings-note">
              No tool server is defined. The assistant answers with the built-in tools only.
            </p>
          ) : null}

          {panel.servers.map((entry) => (
            <ServerRow
              key={entry.name}
              entry={entry}
              online={online}
              armed={armed === entry.name}
              onArm={(name) => setArmed((current) => (current === name ? null : name))}
              onDisarm={() => setArmed(null)}
              onRemove={(name) => {
                onRemove(name);
                setArmed(null);
              }}
              onUpdate={onUpdate}
              onDismissUpdate={onDismissUpdate}
              // One update at a time, across the whole panel: the backend runs each command on its
              // own task and queues these against each other (`mcp/update.py::_serial`), so a second
              // press would not be refused, it would wait — invisibly, behind a button that looks
              // idle. Offering the press and then doing nothing with it is worse than not offering it.
              anyUpdating={panel.servers.some((row) => row.updating)}
              onDismiss={(name) => {
                onSetDismissed(name, true);
                setArmed(null);
              }}
              onSetEnabled={onSetEnabled}
              onSetHead={onSetHead}
              onSetLimits={onSetLimits}
              onSetTool={onSetTool}
              onGrantTool={onGrantTool}
              onSetClassify={onSetClassify}
              canClassify={canClassify}
              classifyRow={classifyRow}
              registerRow={registerRow}
              allowRow={allowRow}
              restarting={restarting}
              onRestart={onRestart}
              toolsOpen={openTools === entry.name}
              onToggleTools={(name) => setOpenTools((current) => (current === name ? null : name))}
              onCopy={canAdd ? copy : undefined}
            />
          ))}

          {panel.dismissed.length > 0 ? (
            <p className="server-dismissed">
              {panel.dismissed.map((name) => (
                <span key={name} className="server-dismissed-item">
                  <code>{name}</code>
                  <span>removed from this list</span>
                  <Tipped id={tipId(`mcp_${name}_bring_back`)} text={BRING_BACK_TEXT}>
                    <button
                      type="button"
                      onClick={() => onSetDismissed(name, false)}
                      disabled={!online}
                    >
                      bring back
                    </button>
                  </Tipped>
                </span>
              ))}
            </p>
          ) : null}
        </section>
      ) : null}

      {panel && canAdd && canSearch ? (
        <section className="registry">
          <h3>find a server in the public registry</h3>

          <form
            className="registry-search"
            onSubmit={(event) => {
              event.preventDefault();
              if (online && !panel.searching && query.trim() !== "") search();
            }}
          >
            <Tipped id={tipId("mcp_registry")} place="below-left" text={REGISTRY_TEXT}>
              <input
                value={query}
                maxLength={QUERY_CHARS}
                placeholder="sqlite, github, calendar"
                aria-label="search the MCP registry"
                onChange={(event) => setQuery(event.target.value)}
                onKeyDown={(event) => {
                  // The submit here is the browser's implicit one, not a handler this page owns, so
                  // the composition guard has to cancel the keystroke rather than decline to act:
                  // an Enter committing a word in an input method would otherwise send the fragment
                  // to the registry. The form's own `onSubmit` cannot see the composition — its
                  // native event is a `SubmitEvent`, which carries no `isComposing` — so the guard
                  // sits on the box. Same predicate as `Composer.tsx` and `MemoryPanel.tsx`.
                  if (event.key === "Enter" && imeComposing(event)) event.preventDefault();
                }}
                disabled={!online || panel.searching}
              />
            </Tipped>
            <Tipped id={tipId("mcp_registry_go")} place="below-left" text={SEARCH_TEXT}>
              <button type="submit" disabled={!online || panel.searching || query.trim() === ""}>
                {panel.searching ? "searching…" : "search"}
              </button>
            </Tipped>
          </form>

          <p className="server-hint">
            Searching downloads nothing, starts nothing, connects to nothing and writes nothing. A
            result fills one of the two forms below and scrolls it into view; the server is added —
            and started, or connected — only when you press add server.
          </p>

          {panel.searching ? <p className="server-wait">{SEARCHING_TEXT}</p> : null}

          {panel.catalog ? (
            <CatalogAnswer
              catalog={panel.catalog}
              online={online}
              used={used}
              canBundles={canBundles}
              onUse={fillFrom}
              onInstallBundle={onInstallBundle}
            />
          ) : null}
        </section>
      ) : null}

      {panel && canAdd ? (
        <form
          className="server-form"
          ref={localFormRef}
          onSubmit={(event) => {
            event.preventDefault();
            if (canSubmit) submit();
          }}
        >
          <h3>add a local server</h3>

          <label htmlFor="mcp_name">name</label>
          <Tipped id={tipId("mcp_name")} text={NAME_TIP}>
            <input
              id="mcp_name"
              placeholder="filesystem"
              value={draft.name}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
              disabled={!online}
            />
          </Tipped>
          {nameProblem ? <p className="field-problem" role="alert">{nameProblem}</p> : null}

          <label htmlFor="mcp_command">command</label>
          <Tipped
            id={tipId("mcp_command")}
            text={
              "The program this app starts, by name or full path — not a shell command line. No " +
              "shell is involved: no quoting to get wrong, no `&&` to smuggle something in; arguments " +
              "belong in the box below. This app starts the process and stops it with itself, so a " +
              "server here never outlives the assistant."
            }
          >
            <input
              id="mcp_command"
              placeholder="npx"
              value={draft.command}
              onChange={(event) => setDraft({ ...draft, command: event.target.value })}
              disabled={!online}
            />
          </Tipped>

          <label htmlFor="mcp_args">arguments</label>
          <Tipped
            id={tipId("mcp_args")}
            text={
              "One argument per space, passed as separate values, not as one string. The version pin " +
              "in the hint is not a style rule: the permission rules name the tool list a server " +
              "advertises, and a floating package can change that list between launches without " +
              "anyone deciding to."
            }
          >
            <input
              id="mcp_args"
              placeholder="-y @modelcontextprotocol/server-filesystem@2025.01.15"
              value={argsText}
              onChange={(event) => setArgsText(event.target.value)}
              disabled={!online}
            />
          </Tipped>
          <p className="server-hint">
            A package must name an exact version. A floating one is refused: it would move the
            tool list the permission rules were written against.
          </p>

          <label htmlFor="mcp_env">environment (KEY=value per line)</label>
          <Tipped
            id={tipId("mcp_env")}
            text={
              "Values this server needs that are not command-line arguments — usually a token. They " +
              "are written to the definitions file on this machine and never sent back to this page: " +
              "the list above shows the key names and never their contents. Re-saving a row with the " +
              "box empty removes the value. The shape rule for this box: one KEY=value per line — a " +
              "line with no = is refused before the button lets anything through, and a popup under " +
              "the box says so."
            }
          >
            <textarea
              id="mcp_env"
              rows={2}
              placeholder="API_TOKEN=…"
              value={envText}
              onChange={(event) => setEnvText(event.target.value)}
              disabled={!online}
            />
          </Tipped>
          {envProblem ? <p className="field-problem" role="alert">{envProblem}</p> : null}
          <p className="server-hint">
            Values are written to the definitions file and never shown back here — only the names
            of the keys appear in the list above.
          </p>

          <label htmlFor="mcp_note">note (optional)</label>
          <Tipped
            id={tipId("mcp_note")}
            text={
              "A line for whoever reads this list next, which will be you. It changes nothing about " +
              "how the server runs — no rule reads it — and it is the only field here allowed to be " +
              "wrong without anything breaking."
            }
          >
            <input
              id="mcp_note"
              placeholder="what this server is for"
              value={draft.note}
              onChange={(event) => setDraft({ ...draft, note: event.target.value })}
              disabled={!online}
            />
          </Tipped>

          <Tipped
            id={tipId("mcp_add")}
            text={
              "Writes this definition to this app's own file and starts the server. The answer is not " +
              "assumed: the list above is repainted from what the process reports, so a refused " +
              "definition — a floating version, a name already taken — shows up as a refusal, not a " +
              "row that looked added. A server that advertises no tool stays in the list with its " +
              "problem beside it."
            }
          >
            <button type="submit" disabled={!canSubmit}>
              add server
            </button>
          </Tipped>
        </form>
      ) : null}

      {/*
       * The second add form (ADR-133): a server this build connects to rather than starts.
       *
       * A section of its own and not two extra boxes in the local form, because the two definitions
       * are mutually exclusive — the backend refuses a remote row that carries a command and a local
       * row that carries a url — and a single form that could type both would be a form whose
       * obvious state ("both boxes filled") can only end in a refusal.
       */}
      {panel && canAdd ? (
        <form
          className="server-form remote-form"
          ref={remoteFormRef}
          onSubmit={(event) => {
            event.preventDefault();
            if (canSubmitRemote) submitRemote();
          }}
        >
          <h3>add a streamable-http server</h3>

          <label htmlFor="mcp_remote_name">name</label>
          <Tipped id={tipId("mcp_remote_name")} text={NAME_TIP}>
            <input
              id="mcp_remote_name"
              placeholder="inference"
              value={remote.name}
              onChange={(event) => setRemote({ ...remote, name: event.target.value })}
              disabled={!online}
            />
          </Tipped>
          {remoteNameProblem ? (
            <p className="field-problem" role="alert">{remoteNameProblem}</p>
          ) : null}

          <label htmlFor="mcp_remote_url">url</label>
          <Tipped
            id={tipId("mcp_remote_url")}
            text={
              "The address this app connects to. Two things are refused before anything is dialled: a " +
              "cleartext http address that is not on this machine, because the token in the box below " +
              "would travel unencrypted to it, and a user:password inside the address, because a " +
              "credential in a url ends up in someone's access log. A local server may still be " +
              "http://127.0.0.1:8000/mcp — that request never leaves this machine."
            }
          >
            <input
              id="mcp_remote_url"
              placeholder="https://example.com/mcp"
              value={remote.url}
              onChange={(event) => setRemote({ ...remote, url: event.target.value })}
              disabled={!online}
            />
          </Tipped>
          <p className="server-hint">
            https, or http only for a server on this machine. A credential does not go in the
            address; it goes in the headers below.
          </p>

          <label htmlFor="mcp_remote_headers">headers (KEY=value per line)</label>
          <Tipped
            id={tipId("mcp_remote_headers")}
            text={
              "Request headers this endpoint needs — usually Authorization: Bearer …. They are " +
              "written to the definitions file on this machine and never sent back to this page: the " +
              "row above shows the key names and never their contents. A registry entry does not say " +
              "which header its endpoint wants, so this box is never filled in for you. The shape " +
              "rule here too: one KEY=value per line — a line with no = is refused before the " +
              "button lets anything through, and a popup under the box says so."
            }
          >
            <textarea
              id="mcp_remote_headers"
              rows={2}
              placeholder="Authorization=Bearer …"
              value={headersText}
              onChange={(event) => setHeadersText(event.target.value)}
              disabled={!online}
            />
          </Tipped>
          {headersProblem ? <p className="field-problem" role="alert">{headersProblem}</p> : null}
          <p className="server-hint">
            Values are written to the definitions file and never shown back here — only the names
            of the keys appear in the list above.
          </p>

          <label htmlFor="mcp_remote_note">note (optional)</label>
          <Tipped
            id={tipId("mcp_remote_note")}
            text={
              "A line for whoever reads this list next, which will be you. It changes nothing about " +
              "how the server runs — no rule reads it — and it is the only field here allowed to be " +
              "wrong without anything breaking."
            }
          >
            <input
              id="mcp_remote_note"
              placeholder="whose server this is"
              value={remote.note}
              onChange={(event) => setRemote({ ...remote, note: event.target.value })}
              disabled={!online}
            />
          </Tipped>

          <Tipped
            id={tipId("mcp_add_remote")}
            text={
              "Writes this definition to this app's own file and connects to the address. The answer " +
              "is not assumed: the list above is repainted from what the process reports, so a " +
              "refused definition — a name already taken, a cleartext address, an address that is not " +
              "there — shows up as a refusal, not a row that looked added. The version has no answer " +
              "here: an address has no release to pin, so the tool list behind it is whatever that " +
              "server advertises next — and an unclassified tool is never offered."
            }
          >
            <button type="submit" disabled={!canSubmitRemote}>
              add server
            </button>
          </Tipped>
        </form>
      ) : null}

      {panel && !canAdd ? (
        <p className="settings-note">
          This backend keeps no tool-server definitions of its own, so nothing can be added from
          here. The list above is what it found in other tools' configuration.
        </p>
      ) : null}

      {/* The backend contract is that a disabled `[delegation]` sends no field at all, and a
          ws-level test pins that. This guard is the second layer (ADR-087's pattern): the
          sentence below asserts the capability *is on*, so it is drawn from the frame's own
          `enabled` and not merely from the frame's presence. The real window painted that lie
          on 2026-10-30 — a disabled build whose call site handed the service over anyway drew
          "Delegation is on in this build's configuration" over a default `entry` of "worker". */}
      {delegation === null || !delegation.enabled ? null : (
        <p className="settings-note">
          {delegation.armed ? (
            <>
              Delegation: <code>{delegation.entry}</code>{" "}
              {delegation.connected ? "is running" : "is armed"} as a worker in{" "}
              <code>{delegation.cwd}</code>. One answer may hand it at most {delegation.maxPerTurn}{" "}
              task{delegation.maxPerTurn === 1 ? "" : "s"}, {delegation.timeoutS} seconds each, and
              its reply is cut to {delegation.maxOutputChars} characters before the model reads it.
              Its tools are code execution, so each one asks you first — until you grant that name
              for this session. It brings its own inference: a worker pointed at the engine this
              assistant asks is refused at startup, which is why this line is here at all.
            </>
          ) : (
            <>
              Delegation is on in this build's configuration, and it started no worker. The reason is
              on the <code>{delegation.entry || "(no entry named)"}</code> row above and in the list
              at the top of this panel.
            </>
          )}
        </p>
      )}

      {panel ? (
        <p className="settings-foot">
          Definitions live in <code>{panel.path}</code>. Servers found in another tool's
          configuration are listed read-only: this app reads that file and never writes it.
        </p>
      ) : null}
    </aside>
  );
}

/**
 * The search box's own limit, which is the command's limit (ADR-082).
 *
 * A longer frame is not rejected to the page: `parse_command` returns `None` for a payload that
 * fails validation, so an over-long search is dropped in silence and the panel would sit waiting
 * for a frame that was never parsed. Stopping the typing here is the only half that can be honest.
 */
const QUERY_CHARS = 200;

function clock(at: number): string {
  return new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

/**
 * What the registry box is, said before it is used rather than after.
 *
 * The address is in the sentence because the alternative is a control whose reach nobody can see:
 * this click sends a phrase out of the app's own process to a third-party service. The measured
 * timings are in it too, because a box that hangs for 25 seconds without saying that 25 seconds is
 * ordinary reads as a broken app, and one that never answers at all reads as a working one.
 */
const REGISTRY_TEXT =
  "Sends this phrase to the public MCP registry (registry.modelcontextprotocol.io) from this app's " +
  "own process — the page is granted no network reach. It is a lookup and nothing more: nothing is " +
  "downloaded, started or written by asking. It is the MCP project's preview service, measured " +
  "answering a real search in 3.2 to 25 seconds, with one request never answering at all; this " +
  "build stops asking after 60 seconds and keeps an answer for ten minutes, so the same phrase " +
  "twice does not ask twice. A phrase is capped at " +
  `${QUERY_CHARS} characters, and the box stops typing past that.`;

/** What the search button promises, which is a request and not an install. */
const SEARCH_TEXT =
  "Asks the registry for servers whose name or description matches every word here — an AND, so " +
  "fewer words find more. The answer is a list of command lines and addresses to read: the registry " +
  "returns every version of every match, and the counts under the box say how many entries that " +
  "was, how many servers it came down to, and how many this build can neither start nor dial.";

/** Why the wait is not a hang. */
const SEARCHING_TEXT =
  "asking the registry… a real search was measured taking 3.2 to 25 seconds, and one request never " +
  "answered at all. This build stops asking after 60 seconds and says so here rather than leaving " +
  "the box waiting.";

/**
 * What `use this` does, and what it does not.
 *
 * The sentence has to carry the one thing the panel cannot check: the command line was written by
 * whoever published the entry, and this build verifies that a package names an exact version and
 * nothing about what the program is for. A button that read `install` would claim both a decision
 * this build did not make and a vetting it did not do.
 *
 * Since ADR-133 the same chip also fills the address form for a remote entry, and the sentence says
 * which of the two it filled and that the view moves — because the click now scrolls, and a bubble
 * that described a form the person is no longer looking at would be describing the wrong thing.
 */
const USE_TEXT =
  "Fills one of the two forms below with what this entry says — the command line into the local " +
  "form, the address into the streamable-http one — and scrolls it into view. Nothing is added by " +
  "this click: the name rule, the pin rule and the reserved-name rule are applied by the backend " +
  "when you press add server. What was filled is the publisher's own words — this build checks " +
  "that a package names an exact version, and nothing about what the program does.";

/**
 * What `install bundle` on a search hit does — the one chip in this panel that really does
 * install, which is why it says so and what it says along with it (ADR-154).
 *
 * `USE_TEXT` refused the word `install` because clicking it added nothing and vetted nothing.
 * This click does install, and the sentence keeps the same discipline from the other side: it
 * names exactly what is checked (the https rule, the registry's published digest, the manifest and
 * the archive members inside the unpacker) and exactly what is not (the author — the format can be
 * signed and this build has no trust root to check a signature against, so it reports *signed, not
 * verified*, in the backend's words). What lands is an ordinary row behind the name rule, the pin
 * rule and the classification wall, and saying that is what stops the chip reading as a shortcut
 * around the rules every other add passes.
 */
const INSTALL_BUNDLE_TEXT =
  "Asks this app to fetch this entry's `.mcpb` file over https, check it against the digest the " +
  "registry published for those bytes — when it named one — unpack it into this app's own bundle " +
  "directory, and write the server its manifest declares into this app's definitions file. What is " +
  "checked is integrity, not trust: a signature this build cannot trace to a root it holds is " +
  "reported as signed and not verified. Nothing is started and nothing is offered: the row that " +
  "lands goes through the same name rule, pin rule and classification wall as a typed definition, " +
  "and its tools stay unoffered until each name is classified.";

/** What the header's install-from-file button does, and what it refuses to do (ADR-154). */
const INSTALL_FILE_TEXT =
  "Opens this window's file picker, filtered to `.mcpb`, and asks this app to unpack the chosen " +
  "file the same way the search chip's download is — the same manifest rules, the same bundle " +
  "directory, and the same ordinary row behind the name rule, the pin rule and the classification " +
  "wall. A cancelled picker sends nothing. A chosen file this window cannot locate on disk also " +
  "sends nothing, and the line under this button says so: the install command names the file by " +
  "its path, and a bare name would be looked for beside the backend's own folder.";

/**
 * The hidden picker's own bubble, mirroring the composer picker's honesty (ADR-154): what the page
 * can learn about a file, and that where is not on that list in this window's webview. It sits on
 * the clipped input so the sentence is attached to the control it constrains — the same reason
 * `Composer.tsx` puts its version there.
 */
const BUNDLE_PICKER_TEXT =
  "The picker the install-from-file button opens. It is in the page because the page is granted no " +
  "filesystem access: what it can learn about a file you chose is its name, its size and its " +
  "bytes, and — in this window's webview — never where it came from. An install needs the " +
  "location, so the pick is sent only when the webview reports one; otherwise the line under the " +
  "button says so.";

/**
 * The sentence for the pick this window could not send, printed in the panel rather than in a
 * bubble because it is an outcome, not a description: something was chosen and nothing happened,
 * and the one sentence that makes that actionable names both why and the way that does work.
 */
const BUNDLE_NO_PATH_TEXT =
  "a file was chosen, but this window's picker reports a name and bytes and no location on disk — " +
  "and the install command names the file by its path. Nothing was sent: a bare name would be " +
  "looked for beside the backend's own folder, not the one it was chosen from. Install from a " +
  "search hit's install bundle button instead, which carries the file's https location and the " +
  "digest the registry published.";

/**
 * The chosen file's location on disk, when the webview reports one at all (ADR-154).
 *
 * The standard `File` object carries a name, a size and bytes, and no path; a few webview bridges
 * add a non-standard `path` property for exactly the case a command like `mcp.install_bundle`
 * needs, and reading it is how this control works on those bridges without pretending this
 * window's own webview is one of them. It is not — wry reports no location — which is not a flaw
 * in the reading and is exactly why the refusal sentence exists.
 */
function bundlePath(file: File): string {
  return (file as File & { path?: string }).path ?? "";
}

/**
 * The sentence the user's own answer asked for: an added third-party server is installed and
 * connected, and its tools are still not offered until each name is classified.
 *
 * It is printed under the results rather than only inside a bubble, because it is the difference
 * between what "add server" sounds like it does and what the panel will actually show afterwards.
 */
const UNCLASSIFIED_TEXT =
  "Adding one starts it. Its advertised tools then appear in its row with `not classified` beside " +
  "each name, and none of them is offered to the model until you classify it — in settings, under " +
  "`[mcp].classify`. So the honest shape of a successful add is a server that is connected with " +
  "nothing the model may ask for, until you say otherwise.";

/**
 * Which row of the answer a "use this" click belongs to.
 *
 * Both halves are needed, and the row list already knows it — that is what its React key is. The
 * registry returns every version of every match, so one package is usually ten rows on the screen,
 * and a flag keyed on the name alone marks all ten as the one that was used. The badge then sits
 * beside rows the person never pressed, which is the panel claiming it filled the form from a
 * version it did not.
 */
function catalogKey(hit: McpCatalogHit): string {
  return `${hit.registry_name}@${hit.version}`;
}

/**
 * The answer to one search: what came back, what was left out, and what the registry did not do.
 *
 * The counts are printed even when the answer is a wall of numbers, because the number a person
 * wants — "how many of these can I actually run" — is only derivable from all of them. The registry
 * returns every version of every match (measured: 100 entries for 10 distinct servers), and most of
 * what it lists is not a stdio process at all (measured: 207 of the first 300 entries carry no
 * package), so a bare "100 results" would describe neither.
 *
 * The last clause is new (ADR-134), and it exists because the other three stopped adding up. Until
 * 2026-11-01 the cap never bit: of the 10 servers a search found, 9 were dropped for carrying no
 * package, so `servers = left out + shown` held by accident. Once a remote entry became a row,
 * `github` answered **27 servers, 0 left out, 12 shown** and 15 servers were counted nowhere — which
 * reads like arithmetic the reader is meant to be able to do. So the sentence names the cap's share
 * instead of leaving it as an absence.
 */
function CatalogAnswer({
  catalog,
  online,
  used,
  canBundles,
  onUse,
  onInstallBundle,
}: {
  catalog: McpCatalogHeld;
  online: boolean;
  used: string | null;
  /** Whether this build can install a bundle — see `Props.canBundles`. */
  canBundles: boolean;
  onUse: (hit: McpCatalogHit) => void;
  onInstallBundle: (source: BundleSource) => void;
}) {
  return (
    <>
      <p className="registry-counts">
        <span>
          {catalog.seen} entr{catalog.seen === 1 ? "y" : "ies"} · {catalog.distinct} server
          {catalog.distinct === 1 ? "" : "s"} · {catalog.dropped} this build can neither start nor
          dial · {catalog.shown} shown
          {catalog.capped > 0 ? (
            /*
             * Only printed when there is something to say. `shown` is the cap whenever `capped` is
             * non-zero, so the sentence can name the number it stopped at without the page knowing
             * the constant.
             */
            <> · {catalog.capped} more it would have shown, past the {catalog.shown} this list stops at</>
          ) : null}
        </span>
        <span className="registry-age">
          {catalog.age_s > 0
            ? `answered from an answer ${Math.round(catalog.age_s)} s old`
            : "asked the registry just now"}{" "}
          · {Math.round(catalog.took_ms)} ms · arrived {clock(catalog.at)}
        </span>
      </p>

      {catalog.error !== "" ? (
        <p className="tool-problem">
          {errorSentence(catalog.error)}
          {catalog.detail !== "" ? (
            <span className="registry-detail">{catalog.detail}</span>
          ) : null}
        </p>
      ) : null}

      {catalog.hits.length === 0 && catalog.error === "" ? (
        <p className="settings-note">
          Nothing in the registry matched “{catalog.query}”. The search needs every word, so fewer
          words find more.
        </p>
      ) : null}

      {catalog.hits.map((hit) => (
        <RegistryRow
          key={catalogKey(hit)}
          hit={hit}
          online={online}
          used={used === catalogKey(hit)}
          canBundles={canBundles}
          onUse={onUse}
          onInstallBundle={onInstallBundle}
        />
      ))}

      {catalog.hits.length > 0 ? <p className="server-hint">{UNCLASSIFIED_TEXT}</p> : null}
    </>
  );
}

/** What each way a lookup can fail means, in the words that say what to do about it. */
function errorSentence(error: string): string {
  switch (error) {
    case "timeout":
      return "the registry did not answer within 60 seconds. A shorter phrase asks it to do less.";
    case "unreachable":
      return "this machine could not reach the registry at all — no network, or something in front of it refusing the request.";
    case "http":
      return "the registry answered with an error instead of a list.";
    case "malformed":
      return "the registry answered with something that is not the list this build expects. Its API is a preview and can change without notice.";
    case "unavailable":
      return "this build has no registry lookup wired in, so this box can never answer. The form below still works exactly as it did.";
    case "empty":
      return "no search term was given.";
    default:
      return `the registry lookup failed: ${error}`;
  }
}

/**
 * One server the registry describes, as a suggestion and not as a row.
 *
 * It is deliberately not a `.server-row`: there is nothing to switch, nothing to remove and no
 * state to colour, because nothing here is running. What it carries is the provenance (the
 * publisher's reverse-DNS name and its repository), the exact command line this build would put in
 * the form — or, since ADR-133, the address it would put in the other one — the variables the
 * package asks for with no values, and the backend's own refusal sentence for the rows it would not
 * accept, including the one case where there is nothing to prefill at all, where the image
 * reference is printed instead so it can be written by hand.
 */
function RegistryRow({
  hit,
  online,
  used,
  canBundles,
  onUse,
  onInstallBundle,
}: {
  hit: McpCatalogHit;
  online: boolean;
  used: boolean;
  /** Whether this build can install a bundle — see `Props.canBundles`. */
  canBundles: boolean;
  onUse: (hit: McpCatalogHit) => void;
  onInstallBundle: (source: BundleSource) => void;
}) {
  return (
    <div
      className="registry-row"
      data-deprecated={hit.status === "deprecated"}
      data-taken={hit.name_taken}
    >
      <div className="registry-head">
        <b>{hit.title !== "" ? hit.title : hit.server_name}</b>
        <span className="registry-version">
          {hit.version}
          {hit.registry_type !== "" ? ` · ${hit.registry_type}` : ""}
        </span>
        {hit.status === "deprecated" ? <span className="registry-flag">deprecated</span> : null}
      </div>

      <span className="registry-name">{hit.registry_name}</span>
      {hit.repository !== "" ? <span className="registry-repo">{hit.repository}</span> : null}
      {hit.description !== "" ? <p className="registry-desc">{hit.description}</p> : null}

      {hit.command !== "" ? (
        <code className="server-command">{[hit.command, ...hit.args].join(" ")}</code>
      ) : hit.url !== "" ? (
        // The address, printed as plainly as a command line is printed (ADR-133). It is the whole
        // of what this hit is: a server running somewhere else, reached over http.
        <code className="server-command">{hit.url}</code>
      ) : hit.identifier !== "" ? (
        <code className="server-command">{hit.identifier}</code>
      ) : null}

      {hit.env.length > 0 ? (
        <span className="server-env">
          env:{" "}
          {hit.env
            .map(
              (variable) =>
                `${variable.name}${variable.required ? " (required)" : ""}${
                  variable.secret ? " (a value, never filled in here)" : ""
                }${variable.default !== "" ? ` — the publisher suggests ${variable.default}` : ""}`,
            )
            .join(", ")}
        </span>
      ) : null}

      {hit.needs.length > 0 ? (
        <p className="server-hint">only you can fill this in: {hit.needs.join(", ")}</p>
      ) : null}
      {hit.problem !== "" ? <p className="tool-problem">{hit.problem}</p> : null}
      {hit.name_taken ? (
        <p className="server-hint">
          the name <code>{hit.server_name}</code> is already used by a server on this machine —
          change it in the form before adding, or this will be refused.
        </p>
      ) : null}

      {/*
       * The chip is offered on any hit this build could act on, which since ADR-133 includes a
       * remote one: the author asked for the same "use this" on a streamable-http result as on the
       * others, and the backend now dials what that fills. What still gets no chip is a hit with
       * nothing to fill — an `oci` image, whose reference is printed above so it can be written by
       * hand into the local form.
       */}
      {hit.command !== "" || hit.url !== "" ? (
        <div className="registry-actions">
          {/*
           * `below` and not the `below-left` the search box above it asks for, because this button is at
           * the *left* end of its row while the box is at the right end. Measured 2026-10-22 in the
           * running window with a nine-row answer on screen: grown leftwards from this button's right
           * edge (x 1398) the sentence ran to x 1155, while the panel's own box starts at x 1303 — 148 px
           * of it, more than half, was never painted and the transcript showed through the gap. The panel
           * clips because it scrolls (`overflow-y: auto`), and `z-index: 9` on the bubble cannot lift it
           * out of a box that clips it. Grown rightwards from x 1324 it ends at x 1567, inside.
           */}
          <Tipped id={tipId(`mcp_registry_${hit.registry_name}_use`)} place="below" text={USE_TEXT}>
            <button type="button" onClick={() => onUse(hit)} disabled={!online}>
              use this
            </button>
          </Tipped>
        </div>
      ) : null}

      {/*
       * The chip an `mcpb` hit gets instead of `use this` (ADR-154). A bundle row has no command
       * line and no address — the manifest decides both at install time, against this machine's
       * runtimes — so the block above never draws on it, and the backend's own `problem` line on
       * such a hit ends by pointing here ("press install bundle"). The gate is the one the backend
       * sets up with it: the chip needs this build's `mcp.bundles` capability *and* the hit's
       * `https` file url — the lookup clears a url the fetcher could not answer to, and on a
       * build with no bundle directory and nowhere to record the row, an installed bundle would
       * be code on disk and no server. What the click hands over is the pair the backend
       * re-checks, unchanged: the hit's own url and the digest the registry published for it.
       */}
      {canBundles && hit.registry_type === "mcpb" && hit.bundle_url !== "" ? (
        <div className="registry-actions">
          {/* The `below` side and its measured reason belong to this row's left end — see the
              comment on the `use this` above, which this chip replaces rather than joins. */}
          <Tipped
            id={tipId(`mcp_registry_${hit.registry_name}_install`)}
            place="below"
            text={INSTALL_BUNDLE_TEXT}
          >
            <button
              type="button"
              onClick={() => onInstallBundle({ url: hit.bundle_url, sha256: hit.bundle_sha256 })}
              disabled={!online}
            >
              install bundle
            </button>
          </Tipped>
        </div>
      ) : null}

      {used ? (
        <p className="server-hint">
          {hit.url !== ""
            ? "the address form holds this address now — read it, fill any header the endpoint " +
              "asks for, then press add server."
            : "the command form holds this command line now — read it, then press add server."}
        </p>
      ) : null}
    </div>
  );
}

/**
 * One server, and what may be done to it.
 *
 * The command line is printed in full even for a read-only entry. A panel that showed only the
 * name would leave "why did this one not start" unanswerable, and the pin — or its absence — is
 * usually the answer.
 *
 * Both removals here are armed in the row by a first click that does nothing but ask, and what
 * they remove differs. `removable` says which rows get one: a definition this app wrote, which is
 * deleted, and the browser server this build assembled at startup, which has no definition to
 * delete and so is dismissed instead (ADR-081). A row found in another tool's configuration gets
 * neither, and keeps its `copy to mine` instead.
 */
function ServerRow({
  entry,
  online,
  armed,
  onArm,
  onDisarm,
  onRemove,
  onDismiss,
  onUpdate,
  onDismissUpdate,
  anyUpdating,
  onSetEnabled,
  onSetHead,
  onSetLimits,
  onSetTool,
  onGrantTool,
  onSetClassify,
  canClassify,
  classifyRow,
  registerRow,
  allowRow,
  restarting,
  onRestart,
  toolsOpen,
  onToggleTools,
  onCopy,
}: {
  entry: McpServerView;
  online: boolean;
  armed: boolean;
  onArm: (name: string) => void;
  onDisarm: () => void;
  onRemove: (name: string) => void;
  /** The removal of a row that has no definition to delete — see `removable`. */
  onDismiss: (name: string) => void;
  /** Ask for a newer release of the package this row runs (ADR-088). */
  onUpdate: (name: string) => void;
  onDismissUpdate: () => void;
  /** Some row's update is in flight, which may not be this one. See the call site. */
  anyUpdating: boolean;
  onSetEnabled: (name: string, enabled: boolean) => void;
  /** The row's "Head" switch (ADR-092). See `Props.onSetHead`. */
  onSetHead: (name: string, allowed: boolean) => void;
  /** The two rate-limit boxes on an owned row (ADR-091). See `Props.onSetLimits`. */
  onSetLimits: (name: string, maxConcurrent: number, minGapMs: number) => void;
  onSetTool: (server: string, tool: string, enabled: boolean) => void;
  /** The grant control on a code-execution row (ADR-108). See `Props.onGrantTool`. */
  onGrantTool: (server: string, tool: string, granted: boolean) => void;
  /** The tier picker on every tool row (ADR-157). See `Props.onSetClassify`. */
  onSetClassify: (server: string, tool: string, effect: ToolEffect | null) => void;
  canClassify: boolean;
  /** The `[mcp].classify` settings row the picker reads, and stages through (ADR-157). */
  classifyRow: SettingDescription | null;
  /** The two settings rows that say whether that grant is saved, staged, or already in force. */
  registerRow: SettingDescription | null;
  allowRow: SettingDescription | null;
  restarting: boolean;
  onRestart: () => void;
  toolsOpen: boolean;
  onToggleTools: (name: string) => void;
  onCopy?: (entry: McpServerView) => void;
}) {
  const state = rowState(entry);
  // Two different removals, and one control: a definition this app wrote can be deleted, and the
  // row this build assembled itself can be dismissed. A row found in someone else's configuration
  // is in neither, because the only thing it can be is switched — see `removeText`.
  const removable = entry.editable || entry.source === "browser";
  // The two rate-limit boxes (ADR-091), held as typed and only while something has been typed. With
  // nothing typed the box shows what the backend has, so a refusal — or any repaint — puts the row
  // back to the numbers on disk instead of keeping a number on screen that nothing ever wrote.
  const [concurrent, setConcurrent] = useState<string | null>(null);
  const [gap, setGap] = useState<string | null>(null);
  const [limitsProblem, setLimitsProblem] = useState("");
  // ...with one exception the row's own commit window forced (ADR-183): the pair just SENT, held as
  // what an un-typed box reads until the backend's answer paints it. Measured on 2026-11-14 in the
  // webview probe against a row whose boxes were empty: commit A (blur on the cap box) and commit B
  // (Enter on the gap box) landed 32 ms apart, B's frame had not repainted `entry` when commit
  // Limits ran, and the un-typed cap box — cleared of its draft by A, unread from a stale `entry` —
  // handed B a `0` that silently took A's `1` back out of the file. Both numbers go in one command,
  // and the point of that (line above `commitLimits`) is that neither lands without the other;
  // reading the other box from pre-commit truth broke that promise inside one paint window. The
  // pending pair clears the moment `entry` carries it. A box that was merely typed at still falls
  // back exactly as before — an un-sent draft, or a parse refusal, paints the disk number and not
  // the typed one; only a number that left this row in a command is held on screen and in the next
  // commit's reading until the backend's own answer replaces it.
  const pending = useRef<{ cap: number; ms: number } | null>(null);
  useEffect(() => {
    if (
      pending.current !== null &&
      entry.maxConcurrent === pending.current.cap &&
      entry.minGapMs === pending.current.ms
    ) {
      pending.current = null;
    }
  }, [entry.maxConcurrent, entry.minGapMs]);
  const concurrentText = concurrent ?? String(pending.current?.cap ?? entry.maxConcurrent);
  const gapText = gap ?? gapSeconds(pending.current?.ms ?? entry.minGapMs);

  /** Both boxes go in one command, so both are read here, and neither lands without the other. */
  function commitLimits() {
    const cap = parseCap(concurrentText);
    const spacing = parseGap(gapText);
    if (cap.problem !== "" || spacing.problem !== "") {
      setLimitsProblem(cap.problem === "" ? spacing.problem : cap.problem);
      return;
    }
    const ms = Math.round(spacing.value * 1000);
    setLimitsProblem("");
    setConcurrent(null);
    setGap(null);
    // A box left at the number it already carried is not a change, and sending it would rewrite the
    // definitions file and repaint every row for a click that asked for nothing.
    if (cap.value === entry.maxConcurrent && ms === entry.minGapMs) return;
    pending.current = { cap: cap.value, ms };
    onSetLimits(entry.name, cap.value, ms);
  }

  return (
    <div
      className="server-row"
      data-connected={entry.connected}
      data-source={entry.source}
      data-state={state}
    >
      <div className="server-head">
        <b>{entry.name}</b>
        <span className="server-state">
          {state === "connected"
            ? `connected · ${entry.tools} advertised`
            : state === "not-connected"
              ? "not connected"
              : "off"}
        </span>
      </div>

      {/*
       * What this row is reached by (ADR-133). A local row prints its command line, because the
       * pin — or its absence — is usually the answer to "why did this one not start". A remote row
       * prints the address it dials and has no pin to print: an address has no release, which is
       * the gap the panel says out loud rather than leaving as a missing box.
       */}
      {isRemote(entry.transport) ? (
        <code className="server-command">{entry.url}</code>
      ) : (
        <code className="server-command">{[entry.command, ...entry.args].join(" ")}</code>
      )}
      {entry.package ? <span className="server-pin">{entry.package}</span> : null}
      <span className="server-source">{sourceLine(entry.source)}</span>
      {entry.envKeys.length > 0 ? (
        <span className="server-env">env: {entry.envKeys.join(", ")}</span>
      ) : null}
      {entry.headerKeys.length > 0 ? (
        <span className="server-env">headers: {entry.headerKeys.join(", ")}</span>
      ) : null}
      {entry.note ? <span className="server-note">{entry.note}</span> : null}
      {entry.problem ? <p className="tool-problem">{entry.problem}</p> : null}
      {entry.enabled && !entry.connected ? (
        <p className="server-wait">
          Its tools are listed here once the server answers. A server that never started has
          nothing to list, so the tool switches are absent rather than empty.
        </p>
      ) : null}

      <div className="server-row-actions">
        <Tipped
          id={tipId(`mcp_${entry.name}_enabled`)}
          text={toggleText(entry)}
        >
          <button
            type="button"
            onClick={() => onSetEnabled(entry.name, !entry.enabled)}
            disabled={!online}
          >
            {entry.enabled ? "turn off" : "turn on"}
          </button>
        </Tipped>
        {/* The "Head" switch (ADR-092), immediately right of the enable switch — on every row
            since ADR-110. The watched surfaces (the browser window, any server acting on the
            desktop) used to have no switch at all, on the argument that a control could not
            contradict the thing the chip is about; what they keep instead is the *default*: those
            rows start allowed, so leaving one alone behaves exactly as before, and switching it off
            is a decision the person can now make. The sentence beside it says what that costs. */}
        <Tipped id={tipId(`mcp_${entry.name}_head`)} text={headText(entry)}>
          <button
            type="button"
            className="head-toggle"
            data-on={entry.headAllowed}
            aria-pressed={entry.headAllowed}
            onClick={() => onSetHead(entry.name, !entry.headAllowed)}
            disabled={!online}
          >
            Head
          </button>
        </Tipped>
        {entry.enabled && !entry.connected ? (
          <Tipped id={tipId(`mcp_${entry.name}_retry`)} text={retryText(entry)}>
            <button
              type="button"
              onClick={() => onSetEnabled(entry.name, true)}
              disabled={!online}
            >
              start again
            </button>
          </Tipped>
        ) : null}
        {entry.updatable ? (
          <Tipped id={tipId(`mcp_${entry.name}_update`)} text={updateText(entry)}>
            <button
              type="button"
              data-busy={entry.updating}
              onClick={() => onUpdate(entry.name)}
              disabled={!online || anyUpdating}
            >
              {entry.updating ? "checking…" : "update"}
            </button>
          </Tipped>
        ) : null}
        {removable ? (
          armed ? (
            <>
              <Tipped
                id={tipId(`mcp_${entry.name}_confirm`)}
                text={confirmText(entry)}
              >
                <button
                  type="button"
                  className="danger"
                  data-armed="true"
                  onClick={() => (entry.editable ? onRemove(entry.name) : onDismiss(entry.name))}
                  disabled={!online}
                >
                  confirm remove
                </button>
              </Tipped>
              <Tipped id={tipId(`mcp_${entry.name}_keep`)} text={keepText(entry)}>
                <button type="button" onClick={onDisarm}>
                  keep
                </button>
              </Tipped>
            </>
          ) : (
            <Tipped id={tipId(`mcp_${entry.name}_remove`)} text={removeText(entry)}>
              <button
                type="button"
                className="danger"
                onClick={() => onArm(entry.name)}
                disabled={!online}
              >
                remove
              </button>
            </Tipped>
          )
        ) : onCopy ? (
          <Tipped
            id={tipId(`mcp_${entry.name}_copy`)}
            text={
              "Copies this command line into the form below, where it becomes a definition this app " +
              "wrote and can therefore edit or remove. The name is the one box not copied as it " +
              "stands: a row found in another tool's file may carry a name that could never be part " +
              "of a tool name here, so it is lower-cased and the rest folded to dashes, and you can " +
              "still change it before pressing add. The original is left alone and stays read-only: " +
              "switching it off was never the same thing as deleting it."
            }
          >
            <button type="button" onClick={() => onCopy(entry)}>
              copy to mine
            </button>
          </Tipped>
        ) : null}
        {entry.editable ? (
          <span className="server-limits">
            <Tipped
              id={tipId(`mcp_${entry.name}_concurrent`)}
              place="below-left"
              text={CONCURRENT_TEXT}
            >
              <input
                type="number"
                min={0}
                max={CONCURRENT_MAX}
                step={1}
                aria-label={`calls at a time for ${entry.name}`}
                value={concurrentText}
                onChange={(event) => setConcurrent(event.target.value)}
                onBlur={commitLimits}
                onKeyDown={(event) => {
                  if (event.key !== "Enter") return;
                  event.preventDefault();
                  commitLimits();
                }}
                disabled={!online}
              />
            </Tipped>
            <span className="server-limits-unit">at a time</span>
            <Tipped id={tipId(`mcp_${entry.name}_gap`)} place="below-left" text={GAP_TEXT}>
              <input
                type="number"
                min={0}
                max={GAP_SECONDS_MAX}
                step={0.1}
                aria-label={`seconds between calls for ${entry.name}`}
                value={gapText}
                onChange={(event) => setGap(event.target.value)}
                onBlur={commitLimits}
                onKeyDown={(event) => {
                  if (event.key !== "Enter") return;
                  event.preventDefault();
                  commitLimits();
                }}
                disabled={!online}
              />
            </Tipped>
            <span className="server-limits-unit">s apart</span>
          </span>
        ) : null}
      </div>

      {limitsProblem ? <p className="server-hint">{limitsProblem}</p> : null}

      {entry.update ? (
        <p className="server-update" data-outcome={entry.update.outcome}>
          <b>{outcomeLine(entry.update.outcome)}</b>
          <span>{entry.update.detail}</span>
          <em>{`asked ${clock(entry.update.at)}`}</em>
          <Tipped
            id={tipId(`mcp_${entry.name}_update_dismiss`)}
            place="below-left"
            text={UPDATE_DISMISS_TEXT}
          >
            <button type="button" onClick={onDismissUpdate}>
              dismiss
            </button>
          </Tipped>
        </p>
      ) : null}

      {entry.toolRows.length > 0 ? (
        <ToolList
          entry={entry}
          online={online}
          open={toolsOpen}
          onToggle={() => onToggleTools(entry.name)}
          onSetTool={onSetTool}
          onGrantTool={onGrantTool}
          onSetClassify={onSetClassify}
          canClassify={canClassify}
          classifyRow={classifyRow}
          registerRow={registerRow}
          allowRow={allowRow}
          restarting={restarting}
          onRestart={onRestart}
        />
      ) : null}
    </div>
  );
}

/**
 * The two bounds the store enforces, mirrored here for a hint and not as a second authority
 * (ADR-091). `mcp/limits.py` owns them and still refuses a number outside them; saying so in the row
 * before the round trip is the same bargain `NAME_PATTERN` strikes with the add form.
 */
const CONCURRENT_MAX = 16;
const GAP_SECONDS_MAX = 600;

const CONCURRENT_TEXT =
  "How many of this server's calls may be running at the same moment. 0 — or an empty box — means " +
  "no cap. A call waiting its turn has not been sent at all, so a cap here never queues work at the " +
  "tool; it holds it back here. One definition is one process, which is why the number stops at 16.";

const GAP_TEXT =
  "The shortest spacing between the moments two calls are allowed to start, in seconds: 1.5 means " +
  "no call may start until 1.5 s after the previous one was allowed to, whether it has finished or " +
  "not — between starts is the shape the far end counts as requests per minute. 0 means no " +
  "spacing. Asking a search server more often than it likes is what makes it answer with a bot " +
  "check instead of results, and this is the only side of the wire this build can throttle.";

/** Milliseconds on the wire, seconds in the box: 1500 is drawn as 1.5, and nothing is as 0. */
function gapSeconds(ms: number): string {
  return String(ms / 1000);
}

/**
 * One box read as the store will read it, with the sentence to say when it cannot be.
 *
 * An empty box is zero, and zero is the value that means "no limit" on both sides of the wire — so
 * clearing a box is how a limit is taken off a row, and the tip says so rather than leaving the
 * person to guess which of 0 and blank switches it off.
 */
function parseCap(text: string): { value: number; problem: string } {
  const trimmed = text.trim();
  if (trimmed === "") return { value: 0, problem: "" };
  const value = Number(trimmed);
  if (!Number.isFinite(value)) {
    return { value: 0, problem: `“${trimmed}” is not a number of calls. Name 0 for no cap.` };
  }
  if (value < 0) return { value: 0, problem: "A cap cannot be below zero. Name 0 for no cap." };
  if (!Number.isInteger(value)) {
    return { value: 0, problem: "Calls at a time has to be a whole number — half a call is not a thing." };
  }
  if (value > CONCURRENT_MAX) {
    return {
      value: 0,
      problem:
        `The cap goes to ${CONCURRENT_MAX} calls at a time. One definition is one process, so a ` +
        "bigger number would only be a longer queue in front of it.",
    };
  }
  return { value, problem: "" };
}

function parseGap(text: string): { value: number; problem: string } {
  const trimmed = text.trim();
  if (trimmed === "") return { value: 0, problem: "" };
  const value = Number(trimmed);
  if (!Number.isFinite(value)) {
    return { value: 0, problem: `“${trimmed}” is not a number of seconds. Name 0 for no spacing.` };
  }
  if (value < 0) return { value: 0, problem: "A spacing cannot be below zero. Name 0 for no spacing." };
  if (value > GAP_SECONDS_MAX) {
    return {
      value: 0,
      problem:
        `The spacing goes to ${GAP_SECONDS_MAX} s — ten minutes. Past that, the switch on this row ` +
        "is the control to use, not a number here.",
    };
  }
  return { value, problem: "" };
}

/**
 * What the removal controls say, which differs by what the row is made of (ADR-081).
 *
 * A bubble that describes an edit the backend will not make is a control that reads as broken the
 * first time someone checks it. Deleting a definition and dismissing a row this build assembled
 * are different acts with different consequences — one leaves nothing behind, the other leaves a
 * name in this app's own file and a line under the list — so the two wordings are kept apart
 * rather than averaged into one sentence that is true of neither.
 */
function removeText(entry: McpServerView): string {
  if (entry.editable) {
    return (
      "Asks, in this row, whether the definition should really go: the row answers with a " +
      "confirm button and a keep button, and nothing is deleted by this click. Only a definition " +
      "this app wrote can be removed here — one it found in another tool's configuration is read, " +
      "never rewritten."
    );
  }
  return (
    "Asks, in this row, whether this build should really stop starting this server: the row " +
    "answers with a confirm button and a keep button, and nothing is stopped by this click. There " +
    "is no definition to delete here — this command line was assembled at startup — so removing " +
    "the row records that decision in this app's own file, and the line under the list puts it " +
    "back."
  );
}

function confirmText(entry: McpServerView): string {
  if (entry.editable) {
    return (
      "Deletes this definition from this app's file and stops the server. A rule that named one " +
      "of its tools then matches nothing — the safe direction. Anything the server already did is " +
      "not undone, and re-adding it means writing the command line again."
    );
  }
  return (
    "Stops the server and takes the row out of this list. Nothing is deleted: the name is written " +
    "to this app's own file as one this build neither assembles nor lists, which is why the line " +
    "under the list can bring it back. A rule that named one of its tools then matches nothing — " +
    "the safe direction — and anything the server already did is not undone."
  );
}

function keepText(entry: McpServerView): string {
  if (entry.editable) {
    return (
      "Cancels the removal. The first click only armed this row: the server is still running and " +
      "its definition is still in the file exactly where it was."
    );
  }
  return (
    "Cancels the removal. The first click only armed this row: the server is still running, the " +
    "row is still in the list, and nothing has been written to this app's file."
  );
}

/**
 * What the update control says, which differs by what the row is made of (ADR-088).
 *
 * Two different acts wear the same word. For a definition this app wrote, "update" is one version
 * tag in a file this app owns; for the built-in browser row, it is a package installer run against a
 * directory on this machine. A bubble that described only the first would be a lie on the row where
 * the second happens, and the second is the row the person is most likely to press.
 *
 * Both wordings say when nothing is fetched: the index is not asked until the button is, and the
 * question is asked by the backend's own process — this window is granted no network reach.
 */
function updateText(entry: McpServerView): string {
  if (entry.source === "browser") {
    return (
      "Asks npm for the newest release of the packages this row runs, and if they are newer, " +
      "installs them into the node_modules tree this row's entry point was read out of — with npm " +
      "told to take exactly those versions and to run none of the fetched packages' own scripts. " +
      "The command line does not change: the install replaces the files behind its entry point. " +
      "Nothing is fetched until this is pressed. In an installed bundle this refuses: a bundle " +
      "carries node and no npm, so a bundle is updated by rebuilding it."
    );
  }
  return (
    "Asks the package index that owns this pin — PyPI for a uvx or pip row, npm for an npx one — " +
    "for its newest release. If that is newer, the new version is written into this definition in " +
    "this app's own file and the server is restarted on it. Nothing else changes: the command, the " +
    "name, the other arguments, the environment and every tool switch stay where they are, and the " +
    "restarted server's tools are classified again from scratch, so a new version does not offer a " +
    "tool nobody approved. Nothing is fetched until this is pressed, and the backend's process " +
    "asks it, not this window's."
  );
}

/**
 * The panel's heading for each of the backend's five outcome words (ADR-088).
 *
 * The words themselves are the shared vocabulary — pinned in both languages by
 * `mcp/update.py::OUTCOMES`, `tests/test_mcp_update.py` and `McpPanel.test.tsx` — and the sentence
 * after this heading is the backend's own, written where the decision was made. This mapping only
 * makes the heading readable: `current` is a true word and a poor heading, and "already newest" is
 * the sentence most people are actually looking for on a machine that has not changed.
 */
function outcomeLine(outcome: string): string {
  switch (outcome) {
    case "updated":
      return "updated";
    case "current":
      return "already newest";
    case "unchanged":
      return "left as it was";
    case "refused":
      return "not updated";
    case "unavailable":
      return "could not check";
    default:
      return outcome;
  }
}

/**
 * What clearing an update answer says it does — and it says plainly that a moved pin is not moved
 * back (ADR-088). Same shape as the panel notice's dismiss, for the same reason: the line is the
 * answer to one click, and the row above it is the record.
 */
const UPDATE_DISMISS_TEXT =
  "Clears this line. It does not undo what it reports: a version written into the definition " +
  "stays written, an installed package stays installed, and a row that was already newest is " +
  "still newest. The row above is the record.";

/**
 * What `bring back` says it does, and it deliberately does not say "starts it now" (ADR-081).
 *
 * Whether the server is running again a second later depends on whether this process still holds
 * the command line it last started that server from, which is a fact about the process and not
 * about this button. The line under the list carries the backend's word for it — `live` or
 * `restart` — and this one stays out of the claim.
 */
const BRING_BACK_TEXT =
  "Allows this server again and puts its row back in the list. Whether it is running again now or " +
  "when the tool servers next start is said by the notice under the list, in the backend's word " +
  "for it and not this button's. Nothing about a definition changes, because there was none to " +
  "change.";

/**
 * The row's state, as one attribute, because the bar down its left now says the same thing the
 * sentence beside it says (ADR-080) and two statements of one fact have to come from one decision.
 *
 * Three values, and they are the panel's own three words. The spelling with a dash is CSS's, not
 * the sentence's — an attribute selector cannot carry a space — and the window gate reads both, so
 * a row whose bar is green while its sentence reads `off` fails there rather than here.
 */
function rowState(entry: McpServerView): "connected" | "not-connected" | "off" {
  if (entry.connected) return "connected";
  return entry.enabled ? "not-connected" : "off";
}

/**
 * The advertised tools of one server, each with its own switch (ADR-068).
 *
 * The list is the backend's, in the backend's order, and it carries every tool the server
 * advertised — including the ones this build refuses to offer. Refusing to list those would leave
 * a person staring at a server that "has 21 tools" with 20 switches, and the missing one would be
 * a mystery; listing them with their reason is what makes the reason actionable.
 *
 * Nothing here is decided locally. Every switch sends a command and the list is repainted from
 * the answer, which is the only way a switch that the backend refused — a tool whose server closed
 * a second ago — shows up as a refusal instead of a row that looked changed.
 *
 * One row is not a switch. A tool whose effect is `code-execution` is refused by a gate in front of
 * this panel, and the sentence beside it used to name two configuration keys the person had to open
 * a file and write (ADR-108). It now has its own control, and that control has four states, because
 * "not granted", "saved and waiting for a restart", "in force" and "in force, with its removal
 * saved" are four different facts — and a button that reads **allow** in all four of them, or
 * **revoke** in the last two, is the defect this row existed to report.
 */
export function ToolList({
  entry,
  online,
  open,
  onToggle,
  onSetTool,
  onGrantTool,
  onSetClassify,
  canClassify,
  classifyRow,
  registerRow,
  allowRow,
  restarting,
  onRestart,
}: {
  entry: McpServerView;
  online: boolean;
  open: boolean;
  onToggle: () => void;
  onSetTool: (server: string, tool: string, enabled: boolean) => void;
  onGrantTool: (server: string, tool: string, granted: boolean) => void;
  onSetClassify: (server: string, tool: string, effect: ToolEffect | null) => void;
  canClassify: boolean;
  classifyRow: SettingDescription | null;
  registerRow: SettingDescription | null;
  allowRow: SettingDescription | null;
  restarting: boolean;
  onRestart: () => void;
}) {
  const offered = entry.toolRows.filter((row) => row.offered).length;
  const off = entry.toolRows.filter((row) => row.reason === "off").length;
  const refused = entry.toolRows.filter((row) => row.reason !== "" && row.reason !== "off").length;
  return (
    <div className="server-tools" data-open={open}>
      <Tipped id={tipId(`mcp_${entry.name}_tools`)} text={toolsText(entry, offered, off, refused)}>
        <button type="button" onClick={onToggle}>
          {open ? "hide tools" : `tools (${entry.toolRows.length})`}
        </button>
      </Tipped>
      {open ? (
        <ul className="tool-rows">
          {entry.toolRows.map((row) => {
            const grant = grantState(entry.name, row.tool, registerRow, allowRow);
            const tier = tierState(entry.name, row.tool, classifyRow);
            // The gate in front of this panel is the one refusing this row, so the row's own switch
            // has nothing to take away: the tool was never in front of the model. The grant control
            // replaces it rather than sitting beside it, and the two coexist on a row that is
            // offered — where the switch acts now and the grant acts on the next launch.
            const gated = row.effect === "code-execution" && row.reason === "code-execution";
            return (
              <li
                key={row.tool}
                data-offered={row.offered}
                data-enabled={row.enabled}
                data-grant={grant}
                data-tier={tierKey(tier)}
              >
                <code>{row.tool}</code>
                <span className="tool-effect">{row.effect}</span>
                {row.reason ? (
                  <span className="tool-reason">{reasonLine(row.reason, grant, canClassify)}</span>
                ) : null}
                {grant === "staged" ? (
                  <p className="tool-grant">
                    saved in this app&apos;s settings file — this process still refuses it
                  </p>
                ) : grant === "withdrawn" ? (
                  // The other half of the same honesty: the file no longer asks for this tool and
                  // this process is still offering it. A row that only said "in force" would be
                  // describing the process and not the click the person just made.
                  <p className="tool-grant">
                    this process runs the lists it started with — it offers {row.tool} until the
                    assistant restarts
                  </p>
                ) : null}
                {tier.staged !== null ? (
                  // Same posture as a staged grant: the click wrote the verdict into the file, the
                  // wall in this process has not read it yet, and the row says which of the two
                  // states it is actually in (ADR-157).
                  <p className="tool-grant">
                    classified {tier.staged} in this app&apos;s settings file — this process still{" "}
                    {row.offered ? `runs it as ${row.effect}` : "refuses it"} until the assistant
                    restarts
                  </p>
                ) : tier.withdrawn ? (
                  // The take-back seen from this side: the line is gone from the table the next
                  // launch will build, and the tool falls back to the shipped table then — while
                  // this process goes on doing what the table it started with told it to.
                  <p className="tool-grant">
                    that line comes out of the table at the next launch — this process still{" "}
                    {row.offered ? `runs it as ${row.effect}` : "refuses it"} until the assistant
                    restarts
                  </p>
                ) : null}
                {canClassify && classifyRow !== null ? (
                  <TierPicker
                    server={entry.name}
                    tool={row.tool}
                    effect={row.effect}
                    tier={tier}
                    online={online}
                    onSet={(effect) => onSetClassify(entry.name, row.tool, effect)}
                  />
                ) : null}
                {row.effect === "code-execution" ? (
                  <GrantControl
                    server={entry.name}
                    tool={row.tool}
                    grant={grant}
                    online={online}
                    grantable={registerRow !== null && allowRow !== null}
                    restarting={restarting}
                    onGrant={(granted) => onGrantTool(entry.name, row.tool, granted)}
                    onRestart={onRestart}
                  />
                ) : null}
                {gated ? null : (
                  <Tipped
                    id={tipId(`mcp_${entry.name}_tool_${row.tool}`)}
                    place="below-left"
                    text={toolToggleText(entry, row, grant)}
                  >
                    <button
                      type="button"
                      onClick={() => onSetTool(entry.name, row.tool, !row.enabled)}
                      disabled={!online}
                    >
                      {row.enabled ? "disallow" : "allow"}
                    </button>
                  </Tipped>
                )}
              </li>
            );
          })}
        </ul>
      ) : null}
    </div>
  );
}

/**
 * The grant control on a code-execution row, in whichever of the four states that row is in.
 *
 * Four states and one control each, because the panel has to be readable without a legend:
 *
 * * **not granted** — one button, **allow**. It is one click rather than two because the click is
 *   recoverable before it costs anything: both keys it writes are restart-required, so the grant
 *   lands as a staged pair the row then shows with an undo, and this process goes on refusing the
 *   tool. The consequence is stated in the bubble rather than hidden behind a confirmation, because
 *   a confirmation you learn to click through is not a safety.
 * * **staged** — the undo, and the restart that would end the wait. Without the undo a staged grant
 *   could only be taken back by editing the file, which is the thing this control exists to remove.
 * * **in force** — **revoke**, which takes both names out of the file. It is not the same control as
 *   the row's switch, and the two are drawn together on such a row: the switch hides the tool from
 *   the model now and leaves the permission in place, and this one removes the permission and waits
 *   for the next launch to make that true.
 * * **in force, removal saved** — the row the revoke click leaves behind, and the reason this control
 *   has four states rather than three. The tool is offered and allowed *now*, and the file no longer
 *   asks for it, so the row says so and offers the restart that would make the removal true and the
 *   undo that would unmake it. Drawn as **in force** with only a **revoke** on it — which is what the
 *   first version did — the row tells a person who just pressed revoke that nothing happened, and
 *   gives them no way to finish what they started except by restarting the app.
 */
function GrantControl({
  server,
  tool,
  grant,
  online,
  grantable,
  restarting,
  onGrant,
  onRestart,
}: {
  server: string;
  tool: string;
  grant: GrantState;
  online: boolean;
  /** Whether this build can stage a permission at all — see `Props.registerRow`. */
  grantable: boolean;
  restarting: boolean;
  onGrant: (granted: boolean) => void;
  onRestart: () => void;
}) {
  // The two states where the rules this process runs on and the rules it saved disagree. Both get
  // the restart, because in both the wait is something the person can end; both get an undo, because
  // in both the click that made the row disagree with the file is one they may want unmade. The undo
  // points the other way in each: a staged grant is undone by taking it out, a staged removal by
  // putting it back.
  if (grant === "staged" || grant === "withdrawn") {
    return (
      <>
        <Tipped
          id={tipId(`mcp_${server}_grant_restart_${tool}`)}
          place="below-left"
          text={RESTART_GRANT_TEXT}
        >
          <button
            type="button"
            className="tool-grant-restart"
            onClick={onRestart}
            disabled={!online || restarting}
          >
            {restarting ? "restarting…" : "restart now"}
          </button>
        </Tipped>
        <Tipped
          id={tipId(`mcp_${server}_grant_undo_${tool}`)}
          place="below-left"
          text={grantText(server, tool, grant, grantable)}
        >
          <button
            type="button"
            onClick={() => onGrant(grant === "withdrawn")}
            disabled={!online || !grantable}
          >
            put it back
          </button>
        </Tipped>
      </>
    );
  }
  if (grant === "in-effect") {
    return (
      <Tipped
        id={tipId(`mcp_${server}_grant_revoke_${tool}`)}
        place="below-left"
        text={grantText(server, tool, grant, grantable)}
      >
        <button type="button" onClick={() => onGrant(false)} disabled={!online || !grantable}>
          revoke
        </button>
      </Tipped>
    );
  }
  return (
    <Tipped
      id={tipId(`mcp_${server}_grant_${tool}`)}
      place="below-left"
      text={grantText(server, tool, grant, grantable)}
    >
      <button type="button" onClick={() => onGrant(true)} disabled={!online || !grantable}>
        allow
      </button>
    </Tipped>
  );
}

/**
 * Whether one tool's grant is in place, and how far.
 *
 * `none` — neither list names it. `staged` — both do, in the value the *next launch* would read, and
 * not in the one this process is reading. `in-effect` — both name it in the running value, and the
 * saved lists agree, so the next launch will offer the tool and let a call through. `withdrawn` —
 * the fourth state, and the one a real window found: the running value names it, so the tool *is*
 * offered and allowed right now, and the saved lists have taken it back out. It is the mirror of
 * `staged`, and it needs its own word for the same reason: a row that reads **in force** and offers
 * only **revoke** tells a person who just pressed revoke that nothing happened, and leaves them no
 * way to end the wait the click started.
 */
type GrantState = "none" | "staged" | "in-effect" | "withdrawn";

/**
 * The two entries one grant writes, spelled the way the backend spells them.
 *
 * Mirrored from `backend/maximus/mcp/grant.py`, and pinned on both sides: the test that renders this
 * row asserts the bubble prints both spelled names, and `tests/test_mcp_grant.py` pins the same two
 * strings against the module that writes them, so a change on either side fails a test rather than
 * drifting. The mirror is worth the risk because the alternative is
 * worse: without these two names the panel cannot tell a staged grant from an in-force one from no
 * grant at all, and it would have to guess from what it last clicked — which is wrong the moment a
 * second window, a restart, or a hand edit moves the file. If either spelling changes on the backend
 * side, that test is where this one fails.
 */
function registerEntry(server: string, tool: string): string {
  return `${server}:${tool}`;
}

function allowEntry(server: string, tool: string): string {
  return `${server}_${tool}`;
}

/** Whether one settings row's value — running or staged — holds one entry. */
function holds(value: unknown, entry: string): boolean {
  return Array.isArray(value) && value.includes(entry);
}

/**
 * Which of the four states this row's grant is in, read off the two settings rows and nothing else.
 *
 * Both halves have to agree, because a grant is a pair: a tool registered but not allowed is offered
 * and then denied at call time, and a tool allowed but not registered is refused before the model
 * ever sees it. Either half on its own is a state a person can reach by editing the file, and the
 * honest reading of it is "not granted yet" — the button then offers the pair, and clicking it
 * finishes what the file started.
 *
 * A settings patch replaces a whole list, so "the saved list does not name it" is a statement about
 * the next launch, not about this one. That is what splits the two states a running grant can be in,
 * and it is why the split is worth a fourth word: the row has to say whether the wait it is showing
 * is a permission waiting to arrive or a removal waiting to land.
 */
function grantState(
  server: string,
  tool: string,
  registerRow: SettingDescription | null,
  allowRow: SettingDescription | null,
): GrantState {
  const qualified = registerEntry(server, tool);
  const model = allowEntry(server, tool);
  const saved =
    registerRow?.has_pending === true &&
    allowRow?.has_pending === true &&
    holds(registerRow.pending, qualified) &&
    holds(allowRow.pending, model);
  if (holds(registerRow?.value, qualified) && holds(allowRow?.value, model)) {
    const pending = registerRow?.has_pending === true || allowRow?.has_pending === true;
    return pending && !saved ? "withdrawn" : "in-effect";
  }
  return saved ? "staged" : "none";
}

/** The five tiers, in the order the wall reads them — the backend's list, not a fourth one. */
const TIER_OPTIONS: ToolEffect[] = [
  "read-only",
  "reversible-write",
  "destructive",
  "code-execution",
  "unclassified",
];

/** What choosing a tier commits the next call to — the sentence the picker promises. */
const TIER_COST: Record<ToolEffect, string> = {
  "read-only": "calls run with no card in front of you",
  "reversible-write": "calls run with no card in front of you",
  destructive: "every call asks you first",
  "code-execution": "the tool stays refused until this app also allows it",
  unclassified: "the tool stays refused — the line only records that the effect is unknown",
};

/** What one classification row's two halves say about one tool (ADR-157). */
interface TierState {
  /** The tier staged into the file for the next launch, or null when no line is staged. */
  staged: ToolEffect | null;
  /** The tier in the table this process built its tool list from, or null when unnamed there. */
  saved: ToolEffect | null;
  /** The running table names this tool, and the staged table has taken that line out. */
  withdrawn: boolean;
}

/**
 * Which side of the restart one tool's classification is on, read off the settings row alone.
 *
 * The same posture `grantState` takes, and for the same reason: what this panel last clicked is
 * not the state — a second window, a restart, or an edit to the file all move it, and only the
 * settings frame sees any of that. The value is a mapping from `<server>:<tool>` keys to tiers,
 * and a tool with no key under either half has no line from this app: what refuses it, or runs
 * it, is the table this build ships, and this control does not edit that one.
 */
function tierState(
  server: string,
  tool: string,
  classifyRow: SettingDescription | null,
): TierState {
  const key = registerEntry(server, tool);
  const running = asTierMap(classifyRow?.value);
  const saved = key in running ? (running[key] as ToolEffect) : null;
  const stagedMap = classifyRow?.has_pending === true ? asTierMap(classifyRow.pending) : null;
  const staged =
    stagedMap !== null && key in stagedMap ? (stagedMap[key] as ToolEffect) : null;
  const withdrawn = stagedMap !== null && !(key in stagedMap) && saved !== null;
  return { staged, saved, withdrawn };
}

/** The mapping shape, defensively: the row's value is `unknown` from the wire. */
function asTierMap(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

/** The state name the row carries, mirroring `data-grant`. */
function tierKey(tier: TierState): "staged" | "withdrawn" | "saved" | "none" {
  if (tier.staged !== null) return "staged";
  if (tier.withdrawn) return "withdrawn";
  return tier.saved !== null ? "saved" : "none";
}

/**
 * The tier picker on a tool row (ADR-157).
 *
 * A dropdown, not a second allow button, because the row already has one and the two answer
 * different questions: **allow/disallow** is the person's mute switch, live this session; the
 * grant control is the permission pair for a tool that runs code; this one says what the tool
 * *does*, which is the verdict the classifier has been printing since ADR-069 and nothing could
 * write. Choosing a tier sends one frame; the select re-reads its own answer from the settings
 * row, so what it shows is the file's state and not a memory of the click.
 */
function TierPicker({
  server,
  tool,
  effect,
  tier,
  online,
  onSet,
}: {
  server: string;
  tool: string;
  /** What this process currently calls the tool — the shipped table's verdict included. */
  effect: ToolEffect;
  tier: TierState;
  online: boolean;
  onSet: (effect: ToolEffect | null) => void;
}) {
  const current = tier.staged ?? tier.saved ?? "";
  return (
    <Tipped
      id={tipId(`mcp_${server}_tier_${tool}`)}
      place="below-left"
      text={tierText(server, tool, effect, tier)}
    >
      <select
        className="tool-tier"
        value={current}
        disabled={!online}
        onChange={(event) =>
          onSet(event.target.value === "" ? null : (event.target.value as ToolEffect))
        }
      >
        <option value="">unset — no line from this app</option>
        {TIER_OPTIONS.map((option) => (
          <option key={option} value={option}>
            {option}
          </option>
        ))}
      </select>
    </Tipped>
  );
}

/** What the picker's bubble says, in the state the row is in. */
function tierText(server: string, tool: string, effect: ToolEffect, tier: TierState): string {
  const head =
    `What you say ${server}:${tool} does — the tier is what every call to it gets decided ` +
    `against, and writing it here is the only way past “not classified”. `;
  const costs = TIER_COST[tier.staged ?? tier.saved ?? effect] ?? "";
  const standing =
    tier.staged !== null
      ? `This line is staged: the next launch reads it, and this process goes on deciding from ` +
        `the table it started with. `
      : tier.saved !== null
        ? `This app already wrote a line for it, and this process is running with it. `
        : `This app has written no line, so what ${effect === "unclassified" ? "refuses it" : "calls it " + effect} is the table this build ships. `;
  const floor =
    `**unset** takes this app's line back out; the tool falls back to the shipped table, or to ` +
    `refused when nothing names it. The floor never moves from here.`;
  return `${head}${costs}. ${standing}${floor}`;
}

/**
 * What the grant control's bubble says, in the state the row is in.
 *
 * The sentence for a grant that has not happened yet has to name the consequence, not only the
 * mechanism, and the consequence is not the same for every tool: a tool belonging to a delegated
 * worker keeps getting a card on every call — the worker gate turns an allow into a question
 * whatever the permission table says — until the person answers one of those cards with "allow
 * for this session", because that gate exempts no session grant either; meanwhile any other tool
 * runs with no card in front of it. (A2, 2026-11-12 audit: the sentence used to promise the card
 * on EVERY call, which outlived its truth by exactly one click of the person's own.)
 * Saying only the second half would be describing the browser's `evaluate` and the worker's
 * `run_command` in the same breath, which is how a person ends up granting one believing the other.
 */
function grantText(
  server: string,
  tool: string,
  grant: GrantState,
  grantable: boolean,
): string {
  if (!grantable) {
    return (
      `This build sent no settings row for [mcp].register_tools or [permissions].allow, so there ` +
      `is no settings file here to stage ${server}:${tool} into, and this panel cannot know ` +
      `whether the grant is already in place. The backend refuses the command and says the same.`
    );
  }
  if (grant === "staged") {
    return (
      `Takes both names back out of the saved lists, so the next launch refuses ${tool} again. ` +
      `Nothing is applied to this process — it is refusing ${tool} already, as the line above this ` +
      `button says. Without this control a staged grant could only be undone by opening the file.`
    );
  }
  if (grant === "in-effect") {
    return (
      `Takes ${server}:${tool} out of [mcp].register_tools and ${server}_${tool} out of ` +
      `[permissions].allow, so the next launch refuses ${tool}. It does not hide the tool from the ` +
      `model in this session — the switch beside this button does that, now, and leaves the ` +
      `permission in place; the two undo different things. The row changes to say the removal is ` +
      `waiting, because a click that changed only the file has to stay visible.`
    );
  }
  if (grant === "withdrawn") {
    return (
      `Puts ${server}:${tool} and ${server}_${tool} back in the saved lists, so the next launch ` +
      `still offers ${tool}. This process runs the lists from before the revoke, which is why ` +
      `${tool} is in front of the model right now; the restart button beside this one is what ` +
      `makes the removal true.`
    );
  }
  return (
    `Grants ${tool} permission to run, from the next launch. One click writes two names into this ` +
    `app's own settings file: ${server}:${tool} in [mcp].register_tools, which lets the tool be ` +
    `offered at all, and ${server}_${tool} in [permissions].allow, which lets a call through the ` +
    `permission rules. Nothing else changes — no server, no command line, no other tool. This ` +
    `process keeps refusing ${tool} until the assistant restarts — a page cannot widen the ` +
    `permission table of the process serving it. Once in force: a tool belonging to a delegated ` +
    `worker gets a card on every call — the worker gate turns an allow into a question whatever ` +
    `these rules say — until you answer one of those cards with "allow for this session"; later ` +
    `calls then run on that grant, each counted on the grants bar; any other tool then runs with ` +
    `no card in front of it.`
  );
}

/** Why a staged grant gets a restart button, and what pressing it costs (ADR-051). */
const RESTART_GRANT_TEXT =
  "Restarts the assistant process so the saved permission takes effect now instead of at the next " +
  "launch you happen to make. A restart drops the conversation this window is showing back to what " +
  "is stored, stops any run in progress, and takes a few seconds; nothing is deleted by it.";

/**
 * What this row's switch does, in the words that say which file the decision lands in.
 *
 * The control is the same on every row; the promise is not. A definition this app wrote is
 * switched by its own flag, in the file this panel already writes. A definition it only read is
 * switched by *name*, in this app's own file, because the file that declares it is one this app
 * reads and never writes — and a bubble that promised the second kind of row would edit its own
 * configuration would be describing something the backend refuses to do.
 */
function toggleText(entry: McpServerView): string {
  if (entry.editable) {
    return entry.enabled
      ? "Stops this app starting the server and takes its tools out of what the model may ask " +
          "for, until it is switched back. The definition stays exactly as it is — this is not a " +
          "delete, and an off server stays in this list with its command line — or its address — " +
          "under it."
      : "Starts the server again and puts its advertised tools back in front of the model. " +
          "Nothing is re-approved by switching it on: each call is still decided by the rules " +
          "and by the card, one call at a time.";
  }
  return entry.enabled
    ? "Closes this server now and keeps it closed. The decision is written in this app's own " +
        "file as a name it refuses to start — the file that declares this server is read and " +
        "never written."
    : "Allows this server again. It starts now only if this app still holds the command line it " +
        "last ran it from; otherwise the notice under this list says the change waits for the " +
        "next start of the tool servers.";
}

/**
 * Why a row that is already switched on still has a start button (ADR-075).
 *
 * "Enabled" and "not connected" are not a contradiction, and the button is what keeps them from
 * looking like one: a start that failed leaves the person's decision in place, because a failure
 * is not a decision to switch the server off, and taking away the only control that retries it
 * would leave them switching the server off and on again to say "try it". The words name what the
 * click sends, since the switch two centimetres away already says "turn off" and this one has to
 * be visibly different from it.
 */
/**
 * The "Head" switch's sentence (ADR-092, as ADR-110 widened it).
 *
 * It has to carry the chip, because the switch means nothing on its own: with the head/headless
 * chip on `head`, an off row is not offered to the model at all while you watch, and in headless
 * mode the switch changes nothing. Since ADR-110 every row has the switch, the watched surfaces
 * included — the browser window this build opened, and any server acting on the desktop. What those
 * rows keep is the default rather than an immunity, so their sentence has to say which way it runs
 * and what taking it back costs: the assistant stops being able to drive the surface you are looking
 * at. That is the one thing this control can do that no other row can, so it is said before the
 * click and not after.
 */
function headText(entry: McpServerView): string {
  if (entry.headExempt) {
    // Which surface, in the words the person would use for it. The browser row is the one this build
    // assembled, so its source says which it is; any other exempt row acts on the desktop.
    const surface =
      entry.source === "browser"
        ? "browser window this app opened"
        : "desktop you are looking at";
    return entry.headAllowed
      ? `${entry.name} is one of the surfaces you are already looking at, so it works while the ` +
        'head/headless chip is on "head" without being allowed first. Press Head to refuse it in ' +
        "head mode: these tools stop being shown to the model and a call naming one is refused, so " +
        `the assistant can no longer drive the ${surface} while you watch. Nothing changes in ` +
        "headless mode, where every server works."
      : `Refused in head mode: while the head/headless chip is on "head", ${entry.name}'s tools are ` +
        "not offered to the model and a call that names one is refused, so the assistant cannot " +
        `drive the ${surface} you are watching. Press Head to let it drive it again. In headless ` +
        "mode this switch changes nothing: every server works there.";
  }
  return entry.headAllowed
    ? `Allows ${entry.name} to act while the head/headless chip is on "head": its tools stay in ` +
        "front of the model while you are watching. Press Head to take that back: in head mode " +
        "the model stops being shown these tools and a call naming one is refused."
    : `With the head/headless chip on "head", ${entry.name}'s tools are not offered to the model ` +
        "at all while you are watching, and a call that names one is refused. Press Head to " +
        "allow this server in front of you. In headless mode this switch changes nothing: every " +
        "server works there.";
}

function retryText(entry: McpServerView): string {
  const remote = isRemote(entry.transport);
  const how = remote
    ? "dial the same address again"
    : "start it again with the same command line";
  // A remote row writes nothing, so the line above it is this app's own sentence about the
  // connection — saying "what the server said" would credit an endpoint with words it never wrote.
  const whence = remote
    ? "The line above is what this app got back from the connection; the log holds all of it. "
    : "The line above quotes what the server said before it died; the log holds all of it. ";
  return (
    `Asks this app to ${how}, without switching it ` +
    `off first. ` +
    (entry.problem
      ? whence
      : "Nothing was reported — it closed before it answered. ") +
    (remote
      ? "An endpoint that was not answering can be answering on the next try."
      : "A server that has to be downloaded can fail one run and come up on the next.")
  );
}

/**
 * What opening this list is for, with the counts that explain why it is shorter than the
 * advertised number the row above reports.
 *
 * The counts are the difference between "21 advertised" and "20 switches", and that difference is
 * exactly the thing a person is entitled to see without asking: some of those tools were refused
 * before this panel had anything to say about them.
 */
function toolsText(entry: McpServerView, offered: number, off: number, refused: number): string {
  const parts = [`${offered} offered to the model`];
  if (off > 0) parts.push(`${off} switched off here`);
  if (refused > 0) parts.push(`${refused} refused before this panel was asked`);
  return (
    `Lists every tool ${entry.name} advertised to this process, one switch each. ` +
    `${parts.join(", ")}. A switch here takes a tool away from the model or gives back one this app ` +
    `already classified — it cannot add a server or a command line. One control on one kind of row ` +
    `can put a refused tool in front of the model: the allow on a tool whose effect is ` +
    `code-execution, which writes two entries into this app's settings file for the next launch ` +
    `and changes nothing about this process.`
  );
}

/** What blocks this tool, in the words that say what to do about it. */
function reasonLine(reason: string, grant: GrantState = "none", canClassify = false): string {
  switch (reason) {
    case "off":
      return "switched off in this panel";
    case "unclassified":
      // The sentence used to end in an instruction with no control behind it: *add it to
      // [mcp].classify*, in a file, while every button on the row wrote something else (ADR-157).
      // There is a picker on the row now, so when the picker is drawn the line points at it; on a
      // build that cannot stage a classification the old sentence stays, because the file really
      // is the only door left.
      return canClassify
        ? "not classified — pick what it does in the tier picker on this row"
        : "not classified — add it to [mcp].classify if you know what it does";
    case "code-execution":
      // This sentence used to be a chore: it named two configuration keys, beside a button labelled
      // **allow** that wrote neither, and left the person to open a file and write them by hand.
      // There is a control now, so the line says what that control does — and which of the two
      // restarts the wait is, because a tool server restarting would not end it.
      return grant === "staged"
        ? "runs arbitrary code — saved for the next restart of the assistant, refused here " +
          "until then"
        : "runs arbitrary code — press allow to save the two entries the next launch reads";
    case "invalid schema":
      return "the schema this server sent is not valid JSON Schema";
    default:
      return reason;
  }
}

/**
 * What this tool's switch does — including the case where it does less than it looks like.
 *
 * Three states, and each gets its own sentence, because the row's two fields answer different
 * questions: `enabled` is what the person asked for and `offered` is what the model is being
 * shown. A tool can be allowed here and still not offered, because a gate in front of this panel
 * refused it — and a bubble that promised to take away something the model was never offered, or
 * to give back something this switch cannot give, describes an action the backend does not take.
 * So the middle case says plainly that this switch changes only the person's own answer.
 */
function toolToggleText(entry: McpServerView, row: McpToolRowView, grant: GrantState): string {
  if (row.offered) {
    return (
      `Takes ${row.tool} out of what the model may ask for, now and after a restart. The server ` +
      `stays connected — only this one name leaves its offer. The decision is written in this ` +
      `app's own file, not in the file that declares the server.` +
      // Two controls on one row have to say which one undoes what, or the person presses the one
      // that looks final and finds the permission still waiting at the next launch.
      (grant === "in-effect"
        ? ` It does not take the permission back: ${row.tool} is allowed by two entries in this ` +
          `app's settings file, and the control that removes those is the one beside this.`
        : grant === "withdrawn"
          ? ` The permission is already out of the saved lists — this process offers ${row.tool} ` +
            `on the lists it started with, and the buttons beside this one are the restart that ` +
            `ends that and the undo that does not.`
          : "")
    );
  }
  if (row.reason !== "" && row.reason !== "off") {
    return (
      `${row.tool} is not offered to the model for another reason: ${reasonLine(row.reason)}. ` +
      `This switch records only your own answer — turning it off changes nothing that is already ` +
      `true, and turning it back on will not make the tool available. The line beside this row ` +
      `says what would have to change.`
    );
  }
  return (
    `Puts ${row.tool} back in front of the model. ${entry.name} advertised it, and this app ` +
    `already connected and classified it, so this cannot bring in a server, a command line, or a ` +
    `tool nobody vetted. Each call is still decided by the rules and by the card, one call at a ` +
    `time.`
  );
}

/** Who wrote this command line, in the words that explain what may be done to it. */
function sourceLine(source: string): string {
  switch (source) {
    case "maximus":
      return "defined here";
    case "browser":
      return "assembled by this build from what it measured on this machine";
    case "claude-user":
      return "from your own Claude configuration — read, never written";
    case "claude-project":
      return "from a project's Claude configuration — read, never written";
    default:
      return `from ${source}`;
  }
}

function Notice({
  notice,
  onDismiss,
}: {
  notice: NonNullable<McpPanelView["notice"]>;
  onDismiss: () => void;
}) {
  return (
    <div className={notice.kind === "applied" ? "settings-notice" : "settings-notice warn"}>
      {notice.kind === "applied" ? (
        <span>
          <b>tool servers</b> —{" "}
          {notice.applied === "restart"
            ? "saved; this definition is used the next time the tool servers start"
            : // A third sentence, because the second one is false of a permission: the two lists a
              // grant writes are read once, when this process builds its tool registry, so a tool
              // server restarting would leave the tool refused. Naming which restart the wait is
              // for is the difference between a saved grant and a claimed one.
              notice.applied === "grant"
              ? "saved; the assistant has to restart before that change is in force"
              : "the change took effect now"}
        </span>
      ) : (
        <span>
          <b>not added</b> — {notice.reason}
          {notice.fields.length > 0 ? <em> ({notice.fields.join(", ")})</em> : null}
        </span>
      )}
      <Tipped
        id={tipId("servers_notice_dismiss")}
        place="below-left"
        text={
          "Clears this line. It does not undo what it reports: a saved definition stays saved, " +
          "and a refused one stays refused. The list above is the record."
        }
      >
        <button type="button" onClick={onDismiss}>
          dismiss
        </button>
      </Tipped>
    </div>
  );
}
