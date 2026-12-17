import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { MaximusConnection } from "./lib/connection";
import type { CoreHandle, CoreStyle } from "./core/scene";
import {
  readCoreStyle,
  readThinking,
  readToolActivity,
  windowStorage,
  writeCoreStyle,
  writeThinking,
  writeToolActivity,
} from "./state/preferences";
import type { MemoryKind, ToolEffect } from "./lib/protocol";
import { HISTORY_LIMIT_MAX, HISTORY_PAGE, SECURITY_LIMIT_MAX, SECURITY_PAGE } from "./lib/protocol";
import { askGone, waitingRows } from "./lib/pending";
import { AboutPanel } from "./components/AboutPanel";
import { ApprovalCard } from "./components/ApprovalCard";
import { GrantsBar } from "./components/GrantsBar";
import { HistoryPanel } from "./components/HistoryPanel";
import { SecurityPanel } from "./components/SecurityPanel";
import { Tipped, tipId } from "./components/InfoTip";
import { CoreView } from "./components/CoreView";
import { Conversation } from "./components/Conversation";
import { DreamPanel } from "./components/DreamPanel";
import { DocumentsPanel } from "./components/DocumentsPanel";
import { MapPanel } from "./components/MapPanel";
import { JobsPanel, type JobCreate, type JobPatch } from "./components/JobsPanel";
import { JobsQueuePanel } from "./components/JobsQueuePanel";
import {
  McpPanel,
  type BundleSource,
  type RemoteDraft,
  type ServerDraft,
} from "./components/McpPanel";
import { MemoryPanel } from "./components/MemoryPanel";
import { PerfPanel } from "./components/PerfPanel";
import { QueueBanner } from "./components/QueueBanner";
import { RestartAsk } from "./components/RestartAsk";
import {
  Composer,
  MAX_ATTACHMENTS,
  MAX_ATTACHMENT_BYTES,
  type PendingAttachment,
} from "./components/Composer";
import { SettingsPanel } from "./components/SettingsPanel";
import { readAppClock } from "./lib/time";
import {
  SkillsPanel,
  type ProposalEdits,
  type SkillCreate,
  type SkillPatch,
} from "./components/SkillsPanel";
import { StatusBar } from "./components/StatusBar";
import { ToolActivity } from "./components/ToolActivity";
import {
  canClassifyTools,
  canInstallBundles,
  canListen,
  canOwnServers,
  canSearchRegistry,
  canToggleHead,
  deriveCoreState,
  deriveDelegation,
  deriveDream,
  deriveDocuments,
  deriveHead,
  deriveJobs,
  deriveMcp,
  derivePerf,
  deriveQueue,
  deriveSkills,
  deriveTools,
  deriveVoice,
  initialState,
  isBusy,
  pendingApprovals,
  reducer,
  voiceToggleCommand,
  type ApprovalView,
  type MaximusState,
} from "./state/reducer";

export default function App() {
  const [state, dispatch] = useReducer(reducer, initialState);
  const [draft, setDraft] = useState("");
  const [showSettings, setShowSettings] = useState(false);
  const [showMemory, setShowMemory] = useState(false);
  const [showDream, setShowDream] = useState(false);
  const [showJobs, setShowJobs] = useState(false);
  const [showSkills, setShowSkills] = useState(false);
  const [showServers, setShowServers] = useState(false);
  const [showAbout, setShowAbout] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [showDocuments, setShowDocuments] = useState(false);
  // The corpus map drawer (ADR-170): the tenth flag, named in every other drawer's zeroing from
  // the day it mounted — 166's scar says a drawer without a name in the gesture is a drawer that
  // resurrects unre-read when the covering drawer closes.
  const [showMap, setShowMap] = useState(false);
  // The map's display posture (ADR-171): false is the 560 px drawer the stage reserves, true
  // paints the same held frame over the whole application surface. It sits here, beside
  // `showMap`, because it is this window's posture and no backend truth — same split as every
  // showX flag (the reducer keeps only what the wire says), and 168's no-command law: widening
  // changes nothing anyone could ask a command about, so no command exists for it.
  const [mapExpanded, setMapExpanded] = useState(false);
  // The security journal drawer (ADR-194): the eleventh flag, named in every other drawer's zeroing
  // and in every guard from the day it mounted — the same 166 law the tenth name was added under,
  // because a drawer this scan and this gesture do not know is a drawer that resurrects unre-read.
  const [showSecurity, setShowSecurity] = useState(false);
  // The Jobs queue drawer (ADR-202): the twelfth flag, named in every other drawer's zeroing from
  // the day it mounted — the 166 law again, because a drawer this scan and this gesture do not
  // know is a drawer that resurrects unre-read.
  const [showQueue, setShowQueue] = useState(false);
  // The corrections typed into the skills confirmation step. They live here rather than in the
  // panel because the panel is unmounted the moment the drawer closes, while the proposal those
  // corrections belong to is window state that survives it: stepping out to read the conversation
  // a draft was distilled from must not silently put the model's words back in the boxes. Same
  // reason the composer's own draft lives up here. Keyed to the proposal id, so a second
  // proposal can never inherit them.
  const [skillProposalEdits, setSkillProposalEdits] = useState<ProposalEdits | null>(null);
  // How the core looks. Not a backend setting: the sidecar does not act on it, and a cosmetic
  // choice that round-trips through a settings patch can come back refused, which would make the
  // picker lie. It is remembered in this window's own storage — see `state/preferences.ts`.
  const [coreStyle, setCoreStyle] = useState<CoreStyle>(() => readCoreStyle(windowStorage()));
  // Whether this window draws the tool-activity rows (ADR-077). Not a backend setting either: the
  // sidecar draws nothing, and the choice is only about how much of this window's height goes to the
  // transcript. Shown unless this window has been told otherwise.
  const [activityShown, setActivityShown] = useState<boolean>(() =>
    readToolActivity(windowStorage()),
  );
  // Whether this window shows the model's own reasoning (ADR-087). Unlike the two above, this one
  // is also *said to the sidecar*, because the sidecar is what decides whether the text reaches
  // this socket at all. The local copy is what the button reads and what a reconnect re-sends;
  // hidden until asked, which is the backend's default as well.
  const [thinkingShown, setThinkingShown] = useState<boolean>(() =>
    readThinking(windowStorage()),
  );
  // Files picked for the message being written, and the notice the picker had nowhere else to put.
  // Not backend state: nothing is attached until a message is sent, and a page reload drops them.
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [attachNotice, setAttachNotice] = useState("");

  const connection = useRef<MaximusConnection | null>(null);
  const core = useRef<CoreHandle | null>(null);
  // The turn this window last sent, kept so that "retry" can mean *that* turn rather than whatever
  // happens to be in the box, and so that a retry carries the pictures that went with the question.
  // An uploaded file belongs to a conversation, so the two conversation handlers drop this along
  // with the chips on screen.
  const lastTurn = useRef<{ text: string; attachments: PendingAttachment[] }>({
    text: "",
    attachments: [],
  });
  // The connection effect is mounted once, so its handler reads the chips through a ref — the same
  // reason `thinkingRef` and `historyOpenRef` exist.
  const attachmentsRef = useRef(attachments);
  attachmentsRef.current = attachments;
  const stateRef = useRef(state);
  stateRef.current = state;
  // The connection effect is mounted once, so the only way its handlers can read the current
  // thinking preference is through a ref — a captured `thinkingShown` would re-send whatever the
  // window had chosen when it first opened, on every reconnect.
  const thinkingRef = useRef(thinkingShown);
  thinkingRef.current = thinkingShown;
  // Whether the history drawer is open, for the same reason `thinkingRef` exists: the connection
  // effect is mounted once, so its handler cannot read the current flag directly. The list is the one
  // surface the hello does not carry and the bus does not replay, so a drawer that stayed open across
  // a dropped socket would otherwise be left showing a list this page can no longer vouch for.
  const historyOpenRef = useRef(showHistory);
  historyOpenRef.current = showHistory;
  // The page this window last painted, for the same mounted-once reason as the flag beside it
  // (ADR-151). Re-asking bare would answer a drawer widened to its third page with page one —
  // the drawer silently shrinking its own window under the person's eyes on an event they did
  // not cause. `historyPage()` is the same read `refreshHistory` sends, so the reconnect answers
  // with exactly the window the person was looking at.
  const historyPageRef = useRef({ limit: HISTORY_PAGE, offset: 0 });
  historyPageRef.current = historyPage();
  // The same reason for the About drawer: its content is the one other surface the hello does not
  // carry and the bus does not replay (`about.state` is fetched on open), so a drawer left open
  // across a dropped socket is left holding a build description this page can no longer vouch for —
  // and the reducer drops it on that hello rather than inventing one.
  const aboutOpenRef = useRef(showAbout);
  aboutOpenRef.current = showAbout;
  // And the same twice over for the security drawer (ADR-194): `security.state` is the third surface
  // the hello does not carry and the bus does not replay — with a sharper edge than either neighbour,
  // because the frame reports PERMISSIONS, and the reducer drops it on a reconnect precisely so a
  // grant revoked in another window during the drop cannot stand on screen as if it still did. The
  // page ref keeps the reconnect answering the widened window the person was looking at, not page
  // one — `historyPageRef`'s rule, and `securityPage()` is the same read `refreshSecurity` sends.
  const securityOpenRef = useRef(showSecurity);
  securityOpenRef.current = showSecurity;
  const securityPageRef = useRef({ limit: SECURITY_PAGE, offset: 0 });
  securityPageRef.current = securityPage();

  useEffect(() => {
    const client = new MaximusConnection({
      onEvent: (event) => {
        dispatch({ type: "event", event, at: Date.now() });

        // A new socket is a new view of a channel that starts shut. Whatever this window chose has
        // to be said again before the next turn streams, or the button on screen and the wire
        // underneath it disagree (ADR-087) — and a window that never dropped the link never sees a
        // second hello, so it keeps whatever it already said.
        if (event.type === "session.hello") {
          connection.current?.send({ type: "thinking.show", shown: thinkingRef.current });
          // A drawer left open across the drop asks again, exactly as opening it does. The reducer
          // dropped the list on this hello because nothing on the wire can say whether a conversation
          // was deleted while the socket was down — and a panel that shows rows it cannot vouch for
          // is the one thing a delete list must never do.
          if (historyOpenRef.current) {
            connection.current?.send({ type: "history.list", ...historyPageRef.current });
          }
          // And the same for the About drawer, which drops its content on this hello for the same
          // reason: `about.state` is asked for on open and never replayed, so a drawer that stayed
          // open across the drop would otherwise be blank until the person closed and reopened it.
          if (aboutOpenRef.current) connection.current?.send({ type: "about.refresh" });
          // The security drawer again for the same reason, and it matters here in the other
          // direction: the reducer just DROPPED the surface (a frame kept across the drop could
          // carry a grant another window revoked while the socket was down), so without this re-ask
          // a drawer left open across the drop sits at "asking" until the person closes and
          // reopens it (ADR-194).
          if (securityOpenRef.current) {
            connection.current?.send({ type: "security.list", ...securityPageRef.current });
          }
        }

        if (event.type === "token.delta") core.current?.setEnergy(0.7);

        // The core reacts to voice *state*, not to amplitude. That is a deliberate limit and
        // not an unfinished one: the pipeline publishes transitions, and pushing a level frame
        // every 30 ms over the IPC socket to animate a glow would put a visual effect in front
        // of the path that has to stay responsive.
        if (event.type === "voice.state") {
          const heard = event.payload.state;
          if (heard === "listening") core.current?.setEnergy(0.55);
          if (heard === "speaking") core.current?.setEnergy(0.7);
        }

        if (event.type === "turn.failed" && event.payload.retryable) {
          // A scheduled run's failure is the run row's news, in the Jobs panel. This window never
          // sent that message, so refilling the box here would put a question this person typed
          // hours ago underneath a failure they did not cause. The reducer already keeps the list
          // of run turns — it is the same list that holds their tokens out of the transcript.
          const failedTurn = event.turn_id;
          if (failedTurn && stateRef.current.jobTurnIds.includes(failedTurn)) return;
          // Put the words back where the person can act on them, and the pictures with them: a
          // retry that quietly drops the attachments answers a different question than the one
          // that failed. Never over the top of what they have started in the meantime — a box
          // being typed into and chips just picked belong to the person, not to the retry.
          const sent = lastTurn.current;
          if (!sent.text) return;
          setDraft((current) => (current === "" ? sent.text : current));
          if (attachmentsRef.current.length === 0 && sent.attachments.length > 0) {
            setAttachments(sent.attachments);
          }
        }
      },
      onStatus: (status) => dispatch({ type: "link", status }),
    });
    connection.current = client;
    client.start();
    return () => client.stop();
  }, []);

  const registerCore = useCallback((handle: CoreHandle | null) => {
    core.current = handle;
  }, []);

  // The style is applied to the renderer by CoreView's effect, so this only records the choice
  // and tries to remember it. Writing is best-effort: a window that refuses storage still gets
  // the look for as long as it is open.
  const pickCoreStyle = useCallback((style: CoreStyle) => {
    setCoreStyle(style);
    writeCoreStyle(windowStorage(), style);
  }, []);

  // Hiding the rows hides this window's drawing of them and nothing else. The calls, the refusals and
  // the approvals stay in the reducer and in the backend's record, and the hidden line counts them —
  // so the press that clears the height does not clear the accounting.
  const toggleActivity = useCallback(() => {
    const next = !activityShown;
    setActivityShown(next);
    writeToolActivity(windowStorage(), next);
  }, [activityShown]);

  // Showing the reasoning is not only this window's drawing: the backend holds the text back until
  // it is asked, so the press both repaints and speaks. Turning it off stops the next deltas from
  // arriving at all — the block on screen keeps what already streamed, because this window has no
  // way to un-read text it was handed, and the next turn is the one that comes back empty.
  const toggleThinking = useCallback(() => {
    const next = !thinkingShown;
    setThinkingShown(next);
    writeThinking(windowStorage(), next);
    connection.current?.send({ type: "thinking.show", shown: next });
  }, [thinkingShown]);

  // ...and the same switch, said to this window's own reducer. The command above opens a door that
  // belongs to the backend process, so a second window pressing it would otherwise drop private
  // notes into a renderer that never asked for them; the reducer keeps those out until *this*
  // window has asked (ADR-087). The effect runs on mount as well as on every press, which is the
  // case that matters most: a reloaded window has a stored preference and an empty reducer at the
  // same instant, and the frames start arriving as soon as the socket does.
  useEffect(() => {
    dispatch({ type: "thinkingShown", shown: thinkingShown });
  }, [thinkingShown]);

  /**
   * The close-time ask (ADR-150): every gesture that closes a drawer first passes through
   * `attemptClose`.
   *
   * The ask was wanted in the person's own words: closing a panel after a change that needs a
   * restart should offer "restart now", and pressing no must retain the staged value rather than
   * undo it. The retaining is not code — a staged value was already written to
   * `<data_dir>/settings.json` when the row was saved (ADR-051), so "no" here means only running
   * the close the gesture asked for and changing nothing else. The restart answer reuses the
   * banner's own chain: `settings.restart` → the sidecar exits 3 → the shell relaunches it with the
   * staged values (ADR-051, `main.rs` `supervise`).
   *
   * The waiting set is app-wide, not per-drawer: it is what the *process* would adopt on a
   * relaunch, so closing the jobs drawer with a staged `llm.engine` raises the ask too, and the ask
   * names everything waiting rather than what this drawer touched. `waitingRows` reads the decision
   * off `has_pending` alone — a live-applied row never raises anything, the ADR-146 counter-example
   * pinned in pending.test.ts.
   *
   * `pendingClose` doubles as the "an ask is open" flag: a second close gesture while one is open —
   * and with the header now sticky (ADR-150) the `close` button is always reachable, while a panel's
   * own Escape subscription still fires underneath this ask's — is swallowed rather than re-raised.
   * `settingsRef` mirrors the row list so `attemptClose` stays a stable identity: the panels
   * subscribe to Escape keyed on `onClose`, so none of this block may churn per render.
   */
  // ADR-151: the ask carries only *which panel* it is asking about. Its row list used to be copied
  // at raise time, which froze it: a `settings.updated` from another window, or the withdrawal of a
  // staged value, moved the waiting set underneath an ask still naming the old one. The rows it
  // renders are read live from `state.settings` at the render site, and `askGone` below retires
  // the ask when the set empties or the panel closes by any route.
  const [closeAsk, setCloseAsk] = useState<{ panel: string } | null>(null);
  const pendingClose = useRef<{ panel: string; close: () => void } | null>(null);
  const settingsRef = useRef(state.settings);
  settingsRef.current = state.settings;

  const attemptClose = useCallback((panel: string, close: () => void) => {
    if (pendingClose.current !== null) return;
    const waiting = waitingRows(settingsRef.current);
    if (waiting.length === 0) {
      close();
      return;
    }
    pendingClose.current = { panel, close };
    setCloseAsk({ panel });
  }, []);

  const answerCloseAskRestart = useCallback(() => {
    pendingClose.current = null;
    setCloseAsk(null);
    // The drawer stays open: the person chose the restart, and the settings panel is where the
    // banner says the app is coming back with these values — closing the panel to restart would
    // hide the one surface that narrates the restart.
    restartForSettings();
  }, []);

  const answerCloseAskLater = useCallback(() => {
    const staged = pendingClose.current;
    pendingClose.current = null;
    setCloseAsk(null);
    staged?.close();
  }, []);

  // Which drawers are up, keyed by the names `attemptClose` uses. Recomputed every render; the
  // effect below and the render guard for the ask both read it, and it is the open flags alone —
  // the same values the panels' chips already read — so there is no second source of truth about
  // what is open.
  const openPanels: Record<string, boolean> = {
    settings: showSettings,
    memory: showMemory,
    dream: showDream,
    jobs: showJobs,
    skills: showSkills,
    servers: showServers,
    about: showAbout,
    history: showHistory,
    documents: showDocuments,
    map: showMap,
    security: showSecurity,
    queue: showQueue,
  };

  // (ADR-151) Retire an ask whose subject has gone away on its own. A drawer switch closes the
  // asked-about panel without going through `attemptClose`, and another window's restart empties
  // the waiting set — in either case the question has already been answered by other means, and
  // leaving the ask up would also keep `pendingClose` latched, which is the signal `attemptClose`
  // uses to swallow every later close gesture: a stale ask about a closed panel left all eight
  // close buttons dead. Unlatching drops the staged close, which is right — its close already
  // happened (by the drawer switch) or is no longer wanted (the set emptied); the staged values
  // themselves are untouched either way, exactly as the ask's own contract says.
  useEffect(() => {
    if (closeAsk === null) return;
    if (!askGone(closeAsk.panel, openPanels, state.settings)) return;
    pendingClose.current = null;
    setCloseAsk(null);
  }, [closeAsk, openPanels, state.settings]);

  // Stable identity: the settings panel subscribes to Escape with this in its dependency
  // list, and a fresh closure every render would resubscribe the listener on each one. ADR-150
  // routed every one of these through `attemptClose`, which is itself stable, so the identity this
  // comment defends is unchanged — only the route from the click to `setShow…(false)` got longer.
  const closeSettings = useCallback(
    () => attemptClose("settings", () => setShowSettings(false)),
    [attemptClose],
  );
  const closeMemory = useCallback(
    () => attemptClose("memory", () => setShowMemory(false)),
    [attemptClose],
  );
  const closeDream = useCallback(
    () => attemptClose("dream", () => setShowDream(false)),
    [attemptClose],
  );
  const closeJobs = useCallback(
    () => attemptClose("jobs", () => setShowJobs(false)),
    [attemptClose],
  );
  const closeSkills = useCallback(
    () => attemptClose("skills", () => setShowSkills(false)),
    [attemptClose],
  );
  const closeServers = useCallback(
    () => attemptClose("servers", () => setShowServers(false)),
    [attemptClose],
  );
  const closeAbout = useCallback(
    () => attemptClose("about", () => setShowAbout(false)),
    [attemptClose],
  );
  const closeHistory = useCallback(
    () => attemptClose("history", () => setShowHistory(false)),
    [attemptClose],
  );
  const closeDocuments = useCallback(
    () => attemptClose("documents", () => setShowDocuments(false)),
    [attemptClose],
  );
  const closeMap = useCallback(
    () => attemptClose("map", () => setShowMap(false)),
    [attemptClose],
  );
  const closeSecurity = useCallback(
    () => attemptClose("security", () => setShowSecurity(false)),
    [attemptClose],
  );
  const closeQueue = useCallback(
    () => attemptClose("queue", () => setShowQueue(false)),
    [attemptClose],
  );

  /**
   * Open the explorer, and ask for a fresh surface on the way in.
   *
   * `memory.state` is state rather than history and is never replayed, so a page that has
   * been open since before anything was stored would otherwise show an empty list until the
   * user did something to change it. One command on open is what makes the panel agree with
   * the store instead of with the last frame that happened to arrive.
   *
   * The explorer also asks for the journal snapshot, because it now carries the consolidation
   * controls: `dream.state` is state and is never replayed either, so a strip that only waited
   * for a frame would open claiming this build has no consolidation pass on a build that has
   * one and simply has not been asked yet.
   *
   * The other drawers close here rather than being covered by a render guard: a chip that
   * looked pressed and changed nothing is a claim about the click that the click did not make.
   */
  const openMemory = useCallback(() => {
    setShowSettings(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowMemory(true);
    connection.current?.send({ type: "memory.list" });
    connection.current?.send({ type: "dream.list" });
  }, []);

  /**
   * Open the dream journal, and ask for a fresh snapshot on the way in.
   *
   * The same rule as the explorer, and a sharper one: `dream.state` is never replayed, and a
   * job may have run at 03:30 while this window was closed or the sidecar was restarting. A
   * journal that opened blank because no frame happened to arrive since boot would read as
   * "nothing ran overnight", which is the one thing this panel must not assert.
   */
  const openDream = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowDream(true);
    connection.current?.send({ type: "dream.list" });
  }, []);

  /**
   * Open the Jobs panel, and ask for a fresh snapshot on the way in.
   *
   * The same rule as the journal, and it earns its keep here more than anywhere: a job may have
   * run — or failed — at 09:00 while this window was closed, and a panel that opened blank because
   * no `jobs.state` frame happened to arrive since boot would read as "it never ran". The run log
   * is the point of this panel, so it is fetched rather than waited for.
   */
  const openJobs = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowServers(false);
    setShowSkills(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowJobs(true);
    connection.current?.send({ type: "job.list" });
  }, []);

  /**
   * Open the Skills panel, and ask for a fresh snapshot on the way in.
   *
   * The same rule as the job list, and it matters for the reason the feature exists: skills are
   * files, and a person may have added, edited or removed one in an editor since this window opened.
   * `skill.list` re-reads the directory, so the panel paints what is on disk rather than the last
   * frame that happened to arrive — and a file that will not load shows up in `problems` instead of
   * quietly vanishing from the list.
   */
  const openSkills = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowSkills(true);
    connection.current?.send({ type: "skill.list" });
  }, []);

  /**
   * Open the tool-server panel, and ask for a fresh list on the way in.
   *
   * The same rule as the other two drawers, and it matters more here: a server may have been
   * started, refused or closed by another window, or by the owner's own supervision, while this
   * window was open. `mcp.servers` is replayed, so a reconnect would catch up — but a window that
   * never dropped would not, and a panel showing a server that is no longer running is a claim
   * about the process that the process no longer makes.
   */
  const openServers = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    // Including About, unlike the older version of this line: the render guard hides the About
    // panel behind this one, but the flag stayed set, so closing servers made a stale About — one
    // that had not re-read its files since — reappear unasked. Same reason every other open
    // zeroes every other flag.
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowServers(true);
    connection.current?.send({ type: "mcp.list" });
  }, []);

  /**
   * Open the About panel, and ask the process to read its own files on the way in (ADR-071).
   *
   * The same shape as every other drawer, and a different reason behind it. The others re-read
   * because something may have moved while this window was closed; this one re-reads because the
   * answer is a set of files that a rebuild replaces under a window that is still open. A panel
   * showing the licence list from before an upgrade under a version number from after it is exactly
   * the drift this drawer exists to catch, so the read happens on the click and never on a timer.
   *
   * `about.state` is not replayed, so there is no stale frame to inherit either: opening the panel
   * is the only way to get one, which is why the payload is not carried in `session.hello`.
   */
  const openAbout = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowAbout(true);
    // The last "open the licence report" click is forgotten with the open. Its sentence belongs to
    // the click, and a panel reopened a minute later has no business still reporting a file it was
    // handed over before the panel was closed.
    dispatch({ type: "clearAboutReport" });
    connection.current?.send({ type: "about.refresh" });
  }, []);

  /**
   * Open the history drawer, and ask for the list on the way in.
   *
   * The most necessary re-read of any drawer here. `history.state` is the one snapshot this protocol
   * does not hand over unasked — the list grows for the life of the machine, so it is fetched when
   * the drawer opens rather than carried in every hello — and the bus never buffers it, so there is no
   * stale frame to inherit either. A drawer that only waited for a frame would open empty on a
   * machine with two hundred conversations, which is the one thing a delete list must never assert.
   */
  const openHistory = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    // The same missing zero `openServers` had: the guard hides About while this drawer is up, and
    // the flag resurrected it, unre-read, when the drawer came down.
    setShowAbout(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowHistory(true);
    connection.current?.send({ type: "history.list" });
  }, []);

  /**
   * Open the Documents panel, and ask for a fresh paint on the way in (ADR-162).
   *
   * The same rule as every other drawer, sharpened once more: `documents.state` is state and is
   * never replayed, and a walk may have been started by another window, or finished, or refused
   * while this window was closed. A panel that opened on the last frame that happened to arrive
   * would call a finished walk "walking" — a Stop button for a run that already landed — or an
   * added root "empty". The ask carries no root, which repaints the surface without fetching a
   * file page, and it is also the one ask that gets the backend to say what the database line is,
   * once per process.
   */
  const openDocuments = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowDocuments(true);
    connection.current?.send({ type: "documents.list", root: "" });
  }, []);

  /**
   * Open the corpus map, and ask for a fresh one on the way in (ADR-170).
   *
   * The ask rides every open, never just the first: the map is a page-shaped answer that is
   * never replayed (the `documents.files` reason at ball scale), so the panel's honesty comes
   * from re-asking — and a scroll over the collection is cheap enough that "fresh every time"
   * costs one query per drawer open. The payload carries no root and no path: the corpus to
   * plot is the corpus already declared, 166's `walk_all` law restated. A running walk is met
   * by the backend with the single-flight sentence rather than a map — the panel says so and
   * asks again when the walking stops.
   */
  const openMap = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    // Re-entry is always non-expanded (ADR-171): the widened posture is one press away and was
    // that person's ask, never a surprise the drawer re-arms by itself. And this ask carries no
    // cap (ADR-173): the box lives in MapPanel's own state, a closed drawer forgot it, so the
    // wire's default answers a fresh drawer — the number never secretly survives a close.
    setMapExpanded(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowMap(true);
    // E4 epoch guard (2026-11-12 audit): this window remembers the ask it sends — a bare ask,
    // no keywords and no floor, is exactly what the backend should answer with a plain frame,
    // and the fold drops any LATE frame that claims a filter this plain ask does not carry.
    dispatch({ type: "mapAsk", query: "", minCosine: null });
    connection.current?.send({ type: "documents.map" });
  }, []);

  /**
   * Open the settings panel (ADR-151).
   *
   * Until now this was the one drawer whose open did not close the others. The render guards made
   * it look exclusive — settings is first among them, so the forgotten drawer went invisible — but
   * the flag stayed set, so closing settings made that drawer reappear, and its chip stayed
   * pressed the whole time settings was open. The other seven closes-then-opens callbacks state
   * why the zeroing belongs in the gesture and not in the guard; settings now obeys the same rule.
   *
   * It asks for nothing on the way in, unlike the other seven, because it is the one drawer whose
   * content does not need a fresh read to be honest: `session.hello` carries the whole settings
   * description and `settings.updated` keeps it current between hellos (reducer.ts, the
   * `settings` field), so the panel always paints from what this process last reported.
   */
  const openSettings = useCallback(() => {
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(false);
    setShowSettings(true);
  }, []);

  /**
   * Open the security journal, and ask for a fresh read on the way in (ADR-194).
   *
   * The same rule as history's, and the necessity is sharper: `security.state` is state, never in
   * the hello and never replayed, because a replayed permission frame is the failure mode this
   * drawer exists to prevent — a grant another window revoked during a dropped socket still on
   * screen would be a lie about what this machine is currently allowed to do. A drawer that only
   * waited for a frame would open at "asking" on a machine with two hundred recorded calls, and
   * that posture reads as an empty journal to anyone who does not know better. The ask is bare:
   * fresh drawer, fresh page one, the window's own horizon coming back on the frame as `since`.
   */
  const openSecurity = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowQueue(false);
    setShowSecurity(true);
    connection.current?.send({ type: "security.list" });
  }, []);

  /**
   * Open the Jobs queue drawer, and ask for a fresh snapshot on the way in (ADR-202).
   *
   * The same rule as the schedule's, and it earns its keep the same way: `queue.state` is state
   * and is never replayed, and rows move status under the engine's hands — a job may have
   * finished, failed, been cancelled or been parked as `paused` while this window was closed. A
   * panel that opened blank because no frame happened to arrive since boot would read as "the
   * queue is empty", the one thing this panel must not assert about a queue the person filled
   * themselves.
   */
  const openQueue = useCallback(() => {
    setShowSettings(false);
    setShowMemory(false);
    setShowDream(false);
    setShowJobs(false);
    setShowSkills(false);
    setShowServers(false);
    setShowAbout(false);
    setShowHistory(false);
    setShowDocuments(false);
    setShowMap(false);
    setShowSecurity(false);
    setShowQueue(true);
    connection.current?.send({ type: "queue.list" });
  }, []);

  /**
   * Hand the picked files to the backend and keep a chip per file while it happens (ADR-066).
   *
   * The upload starts at pick time rather than at send time, so the wait is over before the person
   * finishes typing their question, and a file the backend will not take says so while they are
   * still looking at the composer. Nothing is attached to anything until the message goes: an
   * upload only writes a copy and answers with an id.
   *
   * Two refusals are made here rather than left to the backend, and both are made because this
   * window can see them without asking: a file over the size limit (the sentence is worded as the
   * backend words it, so a person reading one has read the other), and a pick that would go past
   * four files in one message.
   */
  function pickFiles(files: File[]) {
    const link = connection.current;
    if (!link) return;
    const room = Math.max(0, MAX_ATTACHMENTS - attachments.length);
    const accepted = files.slice(0, room);
    if (files.length > accepted.length) {
      setAttachNotice(
        `${files.length - accepted.length} file(s) not added — a message carries ${MAX_ATTACHMENTS}.`,
      );
    } else {
      setAttachNotice("");
    }
    for (const file of accepted) {
      const key = `f_${Math.random().toString(36).slice(2, 10)}`;
      setAttachments((current) => [
        ...current,
        { key, name: file.name, bytes: file.size, state: "uploading" },
      ]);
      if (file.size === 0) {
        // The store's own sentence, checked here so the answer is instant. The contract would also
        // refuse an empty body, but with a list of field complaints under `detail` rather than a
        // sentence a person can read — which is why the two checks a page can do itself are done
        // here and not left to the round trip.
        setAttachments((current) =>
          current.map((item) =>
            item.key === key ? { ...item, state: "failed", error: "the file is empty" } : item,
          ),
        );
        continue;
      }
      if (file.size > MAX_ATTACHMENT_BYTES) {
        setAttachments((current) =>
          current.map((item) =>
            item.key === key
              ? {
                  ...item,
                  state: "failed",
                  error: `the file is ${file.size.toLocaleString("en-US")} bytes and the limit is ${MAX_ATTACHMENT_BYTES.toLocaleString("en-US")}`,
                }
              : item,
          ),
        );
        continue;
      }
      void link.uploadAttachment(file).then(
        (saved) =>
          setAttachments((current) =>
            current.map((item) =>
              item.key === key
                ? { ...item, state: "ready", id: saved.id, name: saved.name, bytes: saved.bytes }
                : item,
            ),
          ),
        (error: unknown) =>
          setAttachments((current) =>
            current.map((item) =>
              item.key === key
                ? {
                    ...item,
                    state: "failed",
                    error: error instanceof Error ? error.message : "the upload failed",
                  }
                : item,
            ),
          ),
      );
    }
  }

  function removeAttachment(key: string) {
    setAttachments((current) => current.filter((item) => item.key !== key));
    setAttachNotice("");
  }

  function submit() {
    const text = draft.trim();
    if (!text) return;
    // Only a chip the backend answered for can travel: an upload still in flight has no id to
    // name, and a refused one has nothing to name. `canSend` keeps the button away from that state;
    // this line is what makes it impossible to reach by Enter.
    if (attachments.some((item) => item.state === "uploading")) return;
    const ids = attachments
      .filter((item) => item.state === "ready" && item.id)
      .map((item) => item.id as string);
    lastTurn.current = {
      text,
      // The chips that were good enough to send are the chips a retry has to carry.
      attachments: attachments.filter((item) => item.state === "ready" && item.id),
    };
    if (connection.current?.send({ type: "turn.submit", text, attachments: ids })) {
      setDraft("");
      // The files belonged to the message that just went. They stay on the backend's disk —
      // nothing in this build deletes an attachment — but this window has no more claim on them.
      setAttachments([]);
      setAttachNotice("");
    }
  }

  function stop() {
    const turnId = stateRef.current.activeTurnId;
    if (turnId) connection.current?.send({ type: "turn.cancel", turn_id: turnId, reason: "user" });
  }

  /**
   * Close this conversation and start the next one.
   *
   * Nothing is cleared locally, and nothing can be deleted from here: the answer is a
   * `conversation.started` frame that either names the conversation that closed and how many
   * rows it kept, or says why nothing moved. The closed half stays on disk — it is what the
   * consolidation pass reads — so this button is what makes a conversation eligible for
   * tonight's run rather than something that scrolls away.
   */
  function newConversation() {
    // Files picked but not sent belong to the conversation they were uploaded into, and the
    // backend refuses an id from a conversation that is no longer current. Dropping the chips here
    // is the honest half of that: keeping them would leave four chips on screen that can only ever
    // come back as "the attached file is no longer there".
    setAttachments([]);
    setAttachNotice("");
    // The same reasoning one level up, and it was missed when this button was written: a question
    // typed for the conversation that just closed belongs to it. Nothing was sent, so nothing was
    // stored — the words were only ever held in this window — and leaving them in the box under a
    // transcript that says "conversation started" reads as though they had gone with the old one.
    setDraft("");
    // And the turn a retry would otherwise resend: its files were uploaded into the conversation
    // that just closed, and the backend refuses an attachment id from a conversation that is no
    // longer current. A retry across that boundary could only come back as a refusal.
    lastTurn.current = { text: "", attachments: [] };
    connection.current?.send({ type: "conversation.new" });
  }

  /**
   * Make an older conversation the one being typed into (the history panel's "open again").
   *
   * Nothing is painted here: the rows arrive back on a `conversation.loaded` frame, read off the
   * store rather than from anything this window remembers, and the same frame moves every other
   * open window. The page cannot fetch a conversation — it has no filesystem and no database — so
   * this function sends an id, the page being looked at, and nothing else.
   *
   * The two fields the boundary clears are cleared here for the same two reasons: an uploaded file
   * belongs to the conversation it was uploaded into, and a question typed for the conversation
   * being left belongs to that one. Nothing was sent, so nothing was stored — but leaving a draft
   * above a transcript that has just changed underneath it reads as though the words had come
   * with the rows.
   */
  function loadConversation(conversationId: string) {
    setAttachments([]);
    setAttachNotice("");
    setDraft("");
    // The same boundary as above, one frame earlier: the remembered turn belongs to the
    // conversation its files were uploaded into.
    lastTurn.current = { text: "", attachments: [] };
    connection.current?.send({
      type: "history.load",
      conversation_id: conversationId,
      ...historyPage(),
    });
  }

  /**
   * Send the failed turn again, as it was sent.
   *
   * Deliberately not `submit()`. The box may hold something else by now: the refill above puts the
   * words back so the person can see what a retry would do, but a box they have since typed into is
   * not the thing that failed, and a button labelled "retry" that sends whatever is under the cursor
   * is a button that sends a different question. The remembered turn carries its attachments for the
   * same reason — a retry that quietly drops the pictures answers something else.
   *
   * What was typed since is left where it is. Retrying must not be a way to lose it, so the box is
   * cleared only while it still holds the words that have just gone.
   */
  function retry() {
    dispatch({ type: "clearFailure" });
    const sent = lastTurn.current;
    const text = sent.text.trim();
    if (!text) return;
    const ids = sent.attachments
      .filter((item) => item.state === "ready" && item.id)
      .map((item) => item.id as string);
    if (!connection.current?.send({ type: "turn.submit", text, attachments: ids })) return;
    setDraft((current) => (current === sent.text ? "" : current));
    const restored = sent.attachments.map((item) => item.key).join(",");
    setAttachments((current) =>
      current.map((item) => item.key).join(",") === restored ? [] : current,
    );
  }

  /**
   * Send a settings patch. Nothing is applied locally: the backend validates the whole
   * configuration, applies it or refuses it, and the answer arrives back as an event — so
   * what the panel shows afterwards is what the process reported, not what we hoped.
   */
  function patchSettings(patch: Record<string, unknown>) {
    connection.current?.send({ type: "settings.update", patch });
  }

  /*
   * The effort picker in the composer (ADR-201): the dropdown is a second view of the settings
   * row for `llm.reasoning_effort`, and a pick is a settings patch like the panel's own — one
   * row, one command, no second mechanism. The value and the choice list are read off the
   * described row (hello's snapshot; `settings.updated` keeps it current, and the fold that
   * repaints the panel's row repaints this picker from the same frame, in every window). The
   * row is LIVE — `LIVE_FIELDS` in `settings.py` — so the pick lands on the next turn, not on a
   * restart, which is what makes a picker in the conversation honest: the next message you send
   * is the thing it changes.
   */
  const reasoningRow =
    state.settings.find((row) => row.path === "llm.reasoning_effort") ?? null;
  const reasoningEffort = typeof reasoningRow?.value === "string" ? reasoningRow.value : null;
  const reasoningEffortOptions = reasoningRow?.options ?? [];

  function pickReasoningEffort(value: string) {
    patchSettings({ "llm.reasoning_effort": value });
  }

  /*
   * The queue hand-off (ADR-202): the words in the box go to the queue engine as a background
   * job, and the row and its status come back as frames — nothing about them is applied locally.
   * The box empties because the press said "send": words left under the cursor after a send
   * invite a second send. The picked files do NOT ride — `queue.add` carries words only, so the
   * button is blocked while files are in the box rather than letting a half-message go (see
   * `queueBlocked`).
   */
  function sendToQueue() {
    const text = draft.trim();
    if (!text) return;
    if (!connection.current?.send({ type: "queue.add", prompt: text })) return;
    setDraft("");
  }

  /**
   * Cancel one row: a running row's worker turn is stopped the way the Stop button stops an
   * answer; a waiting row is simply taken out. Either way the panel repaints from the surface the
   * command is answered with, and the popup is the engine's to send.
   */
  function cancelQueueJob(queueId: string) {
    connection.current?.send({ type: "queue.cancel", queue_id: queueId });
  }

  /**
   * Take a closed row out, conversation first. §6's ordering is the backend's, not this page's
   * guess: the store refuses a running row, removal deletes the worker's exchange with its files,
   * and whatever the answer is, it is the fresh surface the panel paints. This page never drops a
   * row it was not told to drop.
   */
  function removeQueueJob(queueId: string) {
    connection.current?.send({ type: "queue.remove", queue_id: queueId });
  }

  /** Re-ask for the whole queue — the panel's own button, and what opening the chip already does. */
  function refreshQueue() {
    connection.current?.send({ type: "queue.list" });
  }

  /**
   * Ask the sidecar to exit so the shell can bring it back with what the panel staged (ADR-051).
   *
   * Sent and then waited for, like every other command here. The answer is a `settings.restarting`
   * frame from the process that is about to stop, then a closed socket, then a fresh
   * `session.hello` from the one the shell relaunched — and that hello is what tells this page the
   * staged values are now the running ones. Nothing here closes the window or reloads the page: the
   * connection layer re-reads the injected endpoint on every attempt, so a new port arrives without
   * one, and reloading would throw away the panel the person is standing in.
   *
   * The backend refuses this while nothing is staged, which is the only thing between a stray click
   * and a restart loop; the panel does not offer the button in that state anyway.
   */
  function restartForSettings() {
    connection.current?.send({ type: "settings.restart" });
  }

  /**
   * Ask whether the inference endpoint these settings name answers, right now (ADR-076).
   *
   * The click is recorded before the frame comes back so the row can say "probing…" and stop offering
   * a second probe while the first is still in flight. The answer arrives on the bus rather than as a
   * reply on this socket, for the same reason a microphone state does: two windows can be open, and
   * the second is entitled to see that a probe was run and what it reached. Nothing here can choose
   * what gets probed — the command carries no URL, and the probe can only describe what this process
   * is already configured with.
   */
  function testLlmConnection() {
    dispatch({ type: "llmTestRequested" });
    connection.current?.send({ type: "llm.test" });
  }

  /**
   * Press the settings panel's second `test connection` button, the one over the `[rag]` rows
   * (ADR-196). The same ordering law as `testLlmConnection` — the ask is recorded BEFORE the send,
   * so the wait can never be lit by a press that did not happen and can never miss one that did —
   * and the same bus reasoning: the answer is a measurement this process took, and a second
   * window is entitled to see it. The command carries no address; there is nothing here to aim
   * the probe at.
   */
  function testRagConnection() {
    dispatch({ type: "ragTestRequested" });
    connection.current?.send({ type: "rag.test" });
  }

  /**
   * Open or close the microphone.
   *
   * A command and not a settings patch, on purpose: opening a capture device has to be
   * something the user did in this session, so this click is the only way in. The answer
   * comes back as a `voice.state` frame rather than a reply on this socket, because two
   * windows can be open and a microphone that is on is visible to both.
   */
  /**
   * Answer one approval card.
   *
   * Nothing is decided locally: the backend holds the question, and the card changes only
   * when `approval.decided` comes back — which is also how a second window's click closes
   * this one. A click after the deadline is still sent, because the answer the backend
   * gives ("resolved: false") is more informative than a button that silently did nothing.
   */
  function decide(approvalId: string, decision: "allow" | "deny" | "allow_session") {
    connection.current?.send({ type: "approval.decide", approval_id: approvalId, decision });
  }

  /**
   * Take a session grant back.
   *
   * Sent and then waited for, like every other command: the panel repaints from the
   * `approvals.state` frame the backend answers with, so a revoke made in another window lands
   * here the same way, and a revoke that matched nothing shows the current list instead of a
   * message about a race.
   */
  function revokeGrant(tool: string) {
    connection.current?.send({ type: "approvals.revoke", tool });
  }

  /**
   * Memory commands, and nothing else.
   *
   * None of them changes what this panel shows: each one is answered by a `memory.state`
   * frame carrying the whole surface, which is also how a second window's edit arrives and
   * how a refusal to store something becomes visible. A local optimistic edit would show the
   * user a memory the backend might not have accepted.
   */
  function remember(value: string, kind: MemoryKind, subject: string, predicate: string) {
    connection.current?.send({ type: "memory.remember", value, kind, subject, predicate });
  }

  function correct(factId: string, value: string) {
    connection.current?.send({ type: "memory.correct", fact_id: factId, value });
  }

  function forget(factId: string) {
    connection.current?.send({ type: "memory.forget", fact_id: factId });
  }

  function resolve(conflictId: string, keepFactId?: string) {
    connection.current?.send(
      keepFactId
        ? { type: "memory.resolve", conflict_id: conflictId, keep_fact_id: keepFactId }
        : { type: "memory.resolve", conflict_id: conflictId, resolution: "both stand" },
    );
  }

  function searchMemory(query: string) {
    connection.current?.send({ type: "memory.list", query });
  }

  /**
   * Dream commands. Same discipline as the memory ones, for a stronger reason.
   *
   * None of these changes what the journal shows: each is answered by a `dream.state` frame
   * carrying the whole snapshot, and a run answers with `dream.progress` and a final
   * `dream.report`. Accepting a proposal locally would show the user a memory the backend may
   * not have written — and this is the one surface where the machine proposes things *about
   * them* while they are asleep, so "what is in my memory" has to be the process's answer and
   * never this page's guess.
   */
  function runDream(dryRun: boolean) {
    connection.current?.send({ type: "dream.run", dry_run: dryRun });
  }

  function cancelDream(jobId: string) {
    connection.current?.send({ type: "dream.cancel", job_id: jobId });
  }

  function decideDream(proposalId: string, decision: "accept" | "reject") {
    connection.current?.send({ type: "dream.decide", proposal_id: proposalId, decision });
  }

  function refreshDream() {
    connection.current?.send({ type: "dream.list" });
  }

  /**
   * Job commands. Same discipline as the memory and dream ones, and the reason is sharper here.
   *
   * None of these changes what the panel shows: each is answered by a `jobs.state` frame carrying
   * the whole snapshot, and a run answers with the turn frames plus a closed row in that snapshot.
   * A locally-created job would show the user a schedule the backend may not have accepted — and a
   * schedule is the one thing on this screen that carries a *time*, where "the panel says 09:00 and
   * the clock never armed" is exactly the failure this app refuses everywhere else. The same goes
   * for "run now": the row that says what happened is the backend's, not this page's guess.
   */
  // `JobCreate` rather than the form's `JobDraft`: the panel has already parsed the count in its
  // box, so what is spread here is the frame — a draft holding `"15"` would send a string.
  function createJob(draft: JobCreate) {
    connection.current?.send({ type: "job.create", ...draft });
  }

  function updateJob(patch: JobPatch) {
    connection.current?.send({ type: "job.update", ...patch });
  }

  function deleteJob(jobId: string) {
    connection.current?.send({ type: "job.delete", job_id: jobId });
  }

  function runJob(jobId: string) {
    connection.current?.send({ type: "job.run", job_id: jobId });
  }

  function cancelJobRun(runId: string) {
    connection.current?.send({ type: "job.cancel", run_id: runId });
  }

  function refreshJobs() {
    connection.current?.send({ type: "job.list" });
  }

  /**
   * The Documents panel's commands (ADR-162). None of them paints optimistically, and the reason
   * bites harder here than anywhere else in this file: the store rows and the collection's vectors
   * ARE the record, and a "walking" this page invented itself would be a claim that a run started
   * which the backend may have refused — in a sentence the panel would then never show.
   *
   * `documents.stop` carries its root, and the backend refuses a stop that names the wrong one;
   * the honest latency of the word "stopped" is the extractor's ~120 s wall when a file is
   * mid-parse (`rag/index.py`, measured on a real 27 MB PDF in ADR-161), which is why the panel
   * draws the `stopping` flag rather than pretending the press did nothing.
   */
  function documentsAddSource(root: string) {
    connection.current?.send({ type: "documents.add_source", root });
  }

  function documentsRemoveSource(root: string) {
    connection.current?.send({ type: "documents.remove_source", root });
  }

  function documentsIndex(root: string) {
    connection.current?.send({ type: "documents.index", root });
  }

  function documentsWalkAll() {
    // No root: the folders to walk are the ones already declared in the panel (ADR-166),
    // so the press can never name a path nobody added.
    connection.current?.send({ type: "documents.walk_all" });
  }

  function documentsStop(root: string) {
    connection.current?.send({ type: "documents.stop", root });
  }

  function documentsListFiles(root: string, query = "") {
    // A non-empty query answers a cross-corpus page and the backend ignores `root` for it
    // (ADR-167): the search is folder-agnostic by the person's own wording, so the page asks
    // for "every indexed file matching this" rather than filtering a page itself.
    connection.current?.send({ type: "documents.list", root, query });
  }

  function documentsPickFolder() {
    // The browse button (ADR-172): ask the sidecar to open the person's own native folder dialog.
    // The webview cannot do this itself — an absolute path never leaves the page (zero Tauri
    // permissions, and Chromium gives a folder pick only relative names) — so the dialog lives in
    // the sidecar and the chosen path rides a `documents.pick_folder` frame back. The send writes
    // nothing; the panel's add press, unchanged along `documents.add_source`, is what stands a
    // folder up.
    connection.current?.send({ type: "documents.pick_folder" });
  }

  function savePicture(data: string, suggested: string) {
    // The `save…` button over an enlarged picture (ADR-191): the page hands back the very
    // base64 its own `<img>` was painting and a name to prefill a box; the sidecar re-sniffs
    // the bytes, raises the person's own native "save as" dialog, and writes the one file at
    // the place that dialog chose. This send writes nothing by itself — the dialog's OK is
    // the writer — and the answer lands as a `pictures.save` frame, cancel included. No test
    // and no probe may ever press the button: the dialog is a native OS window outside the
    // webview, 172's browse law restated at the second dialog.
    connection.current?.send({ type: "pictures.save", data, suggested });
  }

  function documentsUpdateFile(path: string, query = "") {
    // Keyed on the row the panel is showing — the backend refuses any path its store has no
    // verdict on, so no path nobody indexed can be named at it (ADR-167). `query` says which
    // page the press came from, so the fresh page that rides back is the one in view.
    connection.current?.send({ type: "documents.update_file", path, query });
  }

  function documentsRemoveFile(path: string, query = "") {
    connection.current?.send({ type: "documents.remove_file", path, query });
  }

  function documentsOpenFile(path: string) {
    // Keyed on the row the map got its star from — the backend refuses any path its store has
    // no row for, and hands a real file to the person's real application only for the rest
    // (ADR-170). The answer comes back as sentences on `documents.progress`, the hand-off
    // wording included: this press asks the machine to open something, and the machine's word
    // is what the map prints.
    connection.current?.send({ type: "documents.open_file", path });
  }

  function refreshDocuments() {
    connection.current?.send({ type: "documents.list", root: "" });
  }

  /**
   * Skill commands. None of them changes what the panel shows, and the reason is sharper here than
   * anywhere else in this file: the files under the skills directory *are* the record, so a row this
   * page invented would be a claim that a file exists which the backend may have refused to write.
   *
   * `skillDistil` is the one that is not answered by a repaint. It spends a model call and writes
   * nothing: the answer is a `skills.proposal` frame for the person to read and confirm, and the local
   * `skillDistilRequested` mark exists only so the control that asked can say so while it waits.
   * Confirming is an ordinary `skill.create` carrying the text from that frame — which is what makes
   * the confirmation mean something: what was shown and what is saved are the same bytes.
   */
  function createSkill(skill: SkillCreate) {
    connection.current?.send({ type: "skill.create", ...skill });
  }

  function updateSkill(patch: SkillPatch) {
    connection.current?.send({ type: "skill.update", ...patch });
  }

  function deleteSkill(skillId: string) {
    connection.current?.send({ type: "skill.delete", skill_id: skillId });
  }

  function distilSkill(note: string) {
    dispatch({ type: "skillDistilRequested" });
    connection.current?.send({ type: "skill.distil", note });
  }

  /**
   * The chat-area control the brief asked for: send this conversation to the Skills panel.
   *
   * Two things happen, in this order, and both are needed. The panel opens — so the proposal has
   * somewhere to land, rather than arriving at a window that is not looking — and the conversation is
   * handed to the model, which is the part that makes it a skill rather than a copy-paste job: the
   * transcript is read and treated, and what comes back is the model's own reading of what the
   * conversation was about plus the instruction it thinks follows from it. Nothing is saved by this
   * click, and the panel's Confirm is what would save it.
   */
  function distilFromConversation() {
    openSkills();
    distilSkill("");
  }

  function refreshSkills() {
    connection.current?.send({ type: "skill.list" });
  }

  /**
   * The three download commands (ADR-093), each recorded locally before it goes out.
   *
   * All three are answered by a frame rather than by the send: a search by a `skills.search` carrying
   * the page (or a refusal in the notice), an install and an update by the `skills.state` that contains
   * the row they wrote. None of them is answered by the click, which is why each press sets its own
   * waiting flag here — a clone can run for the whole fetch deadline, and a button that looks idle over
   * a running clone invites exactly the second click the backend refuses.
   *
   * There is no "install and activate" on this wire, and that is the whole design: what an install
   * writes is a skill switched off, and the activate box on the row it produces is a separate press.
   */
  function searchSkills(query: string, owner: string) {
    dispatch({ type: "skillsSearchRequested" });
    connection.current?.send({ type: "skill.search", query, owner });
  }

  function installSkill(source: string, skill: string) {
    dispatch({ type: "skillInstallRequested", source, skill });
    connection.current?.send({ type: "skill.install", source, skill });
  }

  function updateSkillSource(skillId: string) {
    dispatch({ type: "skillUpdateRequested", skillId });
    connection.current?.send({ type: "skill.update_source", skill_id: skillId });
  }

  /**
   * The history commands: read the list, delete one conversation, write one out as markdown.
   *
   * All three are answered by a fresh `history.state` rather than by an acknowledgement, so none of
   * them sets a waiting flag and none of them touches the list optimistically. A delete that painted
   * the row gone before the backend answered would show a success the backend may have refused — and
   * the refusal it may send is not a rare case here: the conversation being typed into is refused by
   * the store, in words, whatever the drawer offered.
   *
   * The page this window last painted is echoed back on the two that change anything, so the repaint
   * that answers a delete shows the neighbours of the row that went rather than the top of the list.
   */
  function historyPage(): { limit: number; offset: number } {
    return { limit: state.history?.limit ?? HISTORY_PAGE, offset: state.history?.offset ?? 0 };
  }

  /**
   * Widen the page rather than slide it.
   *
   * The panel paints whatever the frame carries — every panel's paint is a whole replacement, by
   * design, so a delete in one window is gone from the other's list. That is exactly why asking for
   * "the next 50 at offset 50" is wrong here: the answer would *replace* the 50 on screen, and a
   * button that says "show 50 more" would be a button that hides 50. So the ask is from the same
   * offset, wide enough to hold what is already shown plus one more page.
   *
   * The cap is the backend's own `le=500`, and it is not cosmetic: a command outside that range
   * fails validation at the boundary and is dropped with no answer of any kind, which on screen is
   * a button that does nothing. The panel knows the same number and stops offering the button at it.
   */
  function showMoreHistory() {
    const page = historyPage();
    const seen = state.history?.conversations.length ?? 0;
    connection.current?.send({
      type: "history.list",
      limit: Math.min(page.offset + seen + page.limit, HISTORY_LIMIT_MAX),
      offset: page.offset,
    });
  }

  function deleteConversation(conversationId: string) {
    connection.current?.send({
      type: "history.delete",
      conversation_id: conversationId,
      ...historyPage(),
    });
  }

  function exportConversation(conversationId: string) {
    connection.current?.send({
      type: "history.export",
      conversation_id: conversationId,
      ...historyPage(),
    });
  }

  function refreshHistory() {
    connection.current?.send({ type: "history.list", ...historyPage() });
  }

  /**
   * The security page this window last painted (ADR-194) — `historyPage`'s shape copied, because
   * the backend answers `security.list` with its own `limit`/`offset` echoed back. No window field:
   * the 30-day horizon is a setting the read applies, and the frame carries the stamp it used as
   * `since`, so nothing on this side can widen the window by asking.
   */
  function securityPage(): { limit: number; offset: number } {
    return { limit: state.security?.limit ?? SECURITY_PAGE, offset: state.security?.offset ?? 0 };
  }

  function refreshSecurity() {
    connection.current?.send({ type: "security.list", ...securityPage() });
  }

  /**
   * Widen both journals together rather than slide either (ADR-194).
   *
   * One frame paints both lists as whole replacements, so `showMoreHistory`'s law applies with an
   * extra term: the next ask comes from the same offset at a limit that holds what is ALREADY on
   * screen in the deeper of the two lists plus one more page, capped at the wire's own `le=500` —
   * the same ceiling `SecurityPanel` stops offering its button at, so the number in the sentence
   * and the bound on the command are one number read from the same protocol constant.
   */
  function showMoreSecurity() {
    const page = securityPage();
    const seen = Math.max(
      state.security?.events.length ?? 0,
      state.security?.calls.length ?? 0,
    );
    connection.current?.send({
      type: "security.list",
      limit: Math.min(page.offset + seen + page.limit, SECURITY_LIMIT_MAX),
      offset: page.offset,
    });
  }

  /**
   * Tool-server commands (ADR-036). None of them changes what the panel shows.
   *
   * Each is answered by an `mcp.servers` frame carrying the whole list — or, when the definition
   * was refused, by an `mcp.rejected` frame with the reason and the offending field, followed by
   * the repaint anyway. An optimistic row would show a server the backend may have refused to
   * start, and that is precisely the case that matters here: a floating package version and a
   * pinned one look identical in a text box, and only the answer says which was accepted.
   */
  function addServer(draft: ServerDraft) {
    connection.current?.send({
      type: "mcp.add",
      transport: "stdio",
      name: draft.name,
      command: draft.command,
      args: draft.args,
      env: draft.env,
      note: draft.note,
    });
  }

  /**
   * The other half of the same command (ADR-133): a server this build dials instead of starts.
   *
   * One command and not a new one, because everything that makes an added server safe is the same
   * on both halves — it is a human command, it writes this app's own file, and its tools stay
   * unoffered until each name is classified. What differs is what the backend checks before it
   * writes: a url has no version to pin, so the store and the hub both run the address rule, and a
   * cleartext address to a remote host or a credential inside the address is refused rather than
   * dialled. The header values travel here and are written to the file; the row that comes back
   * names the keys and never the values.
   */
  function addRemoteServer(draft: RemoteDraft) {
    connection.current?.send({
      type: "mcp.add",
      transport: "streamable-http",
      name: draft.name,
      url: draft.url,
      headers: draft.headers,
      note: draft.note,
    });
  }

  /**
   * Install an MCP Bundle (ADR-154) — the download a search hit carried, or a local file.
   *
   * One callback for the one command, with the source as a union: the backend's validator refuses
   * a frame that names both a path and a url or neither, and the union means this window cannot
   * build such a frame in the first place. Nothing here opens, reads or trusts the file — the
   * unpacker in `mcp/bundles.py` judges the manifest and the archive, the download is https-only
   * and hash-checked against the digest the registry published, and the row that lands goes
   * through the store's name and pin rules and the classification wall like any other add. The
   * panel only ever hands over a source it rendered — the hit's own two fields, or a path its
   * picker actually reported — and a pick the webview could not locate is never sent at all.
   */
  function installBundle(source: BundleSource) {
    if ("path" in source) {
      connection.current?.send({ type: "mcp.install_bundle", path: source.path });
      return;
    }
    connection.current?.send({
      type: "mcp.install_bundle",
      url: source.url,
      sha256: source.sha256,
    });
  }

  function removeServer(name: string) {
    connection.current?.send({ type: "mcp.remove", name });
  }

  function setServerEnabled(name: string, enabled: boolean) {
    connection.current?.send({ type: "mcp.set_enabled", name, enabled });
  }

  /**
   * Let one server act while the person is watching, or take that back (ADR-092).
   *
   * One name and one boolean, because the decision is a name in this app's own file — the same
   * shape as the enable and limit commands, and for the same reason: a server declared in another
   * tool's configuration has no definition here, and the decision to let it run while you watch is
   * still this build's to make. The backend refuses the rows that are what head mode *means* —
   * the browser window and any server acting on the desktop — and the row repaints to the file
   * either way, so nothing here decides what the click means.
   */
  function setServerHead(name: string, allowed: boolean) {
    connection.current?.send({ type: "mcp.set_head", name, allowed });
  }

  /**
   * Say how often one row's server may be called (ADR-091).
   *
   * Both numbers travel together, because they are one row's two boxes and one write to one file:
   * sending them separately would let a half-edited pair land, and the second send would overwrite
   * the first. The numbers arrive as the panel parsed them — a cap in calls, a spacing in
   * milliseconds — and nothing here decides what they mean: the backend refuses a row it does not
   * own and a number outside its own bounds, and the row repaints to what is on disk either way.
   */
  function setServerLimits(name: string, maxConcurrent: number, minGapMs: number) {
    connection.current?.send({
      type: "mcp.set_limits",
      name,
      max_concurrent: maxConcurrent,
      min_gap_ms: minGapMs,
    });
  }

  /**
   * Take a row this build assembled itself out of the panel, or put it back (ADR-081). Separate
   * from `removeServer` because the two remove different things: that one deletes a definition
   * this app wrote, and this one records a decision about a command line this build assembles.
   */
  function setServerDismissed(name: string, dismissed: boolean) {
    connection.current?.send({ type: "mcp.set_dismissed", name, dismissed });
  }

  /** One advertised tool, by the name the server advertises it under (ADR-068). */
  function setToolEnabled(server: string, tool: string, enabled: boolean) {
    connection.current?.send({ type: "mcp.set_tool_enabled", server, tool, enabled });
  }

  /**
   * Ask for one code-execution tool to be allowed, or take that back (ADR-108).
   *
   * This is the click that replaces editing a file. The person was told, in the tools panel, that a
   * tool "needs [mcp].register_tools and an explicit allow rule" — two keys in a file — while the
   * button beside that sentence wrote nothing, so the sentence was a description of a chore and not
   * an offer.
   *
   * What the click does *not* do is decided by the backend, not here: both keys are restart-required,
   * so the pair is staged into this app's own `settings.json` and kept out of the running process,
   * and the tool stays refused until the assistant restarts. That is the standing rule about a page
   * widening the permission table of the process serving it, and nothing in this window can ask for
   * an exception to it — there is no "apply now" to send.
   */
  function grantTool(server: string, tool: string, granted: boolean) {
    connection.current?.send({ type: "mcp.grant_tool", server, tool, granted });
  }

  /**
   * Stage one tool's effect tier into `[mcp].classify`, or take the line back out (ADR-157).
   *
   * The tier picker on each tool row is this. The person whose installed bundle sat at *offers 0
   * tool(s) (91 refused)* was being told to write the verdict into a table no control could
   * write, so the picker writes it — a tier, not an allow switch, because the tier is what each
   * call gets decided against and a boolean would silently pick one for every tool it touched.
   *
   * As with the grant pair, this window only asks. The line is staged into the app's own
   * `settings.json` and kept out of the running process — the tool stays refused here until the
   * assistant restarts — which is the standing rule about a page widening the table that decides
   * what its own process may do.
   */
  function setClassify(server: string, tool: string, effect: ToolEffect | null) {
    connection.current?.send({ type: "mcp.set_classify", server, tool, effect });
  }

  function refreshServers() {
    connection.current?.send({ type: "mcp.list" });
  }

  /**
   * Ask the public MCP registry for servers matching one phrase (ADR-082).
   *
   * The click is recorded before the frame comes back so the panel can say "searching…" and stop
   * offering a second lookup while one is in flight — the measured service took up to 25 s for a
   * real search, never answered one at all, and sends no cache or rate-limit headers, so every press
   * is another request to someone else's preview deployment.
   *
   * Nothing here reaches the registry from this page: the webview is granted no network reach, the
   * address is a constant inside the backend's own lookup, and the answer is a list of command lines
   * to read rather than anything this window can act on. The panel caps the box at the same 200
   * characters the command allows, because a longer frame is dropped without a word back.
   */
  function searchRegistry(query: string) {
    dispatch({ type: "mcpSearchRequested" });
    connection.current?.send({ type: "mcp.search", query });
  }

  /**
   * Ask whether one row has a newer release than it runs, and take it if there is (ADR-088).
   *
   * The click is recorded first so the row can say it is working and no other row can claim it. That
   * is not decoration: the backend gives an index lookup 20 s before calling it a timeout and gives
   * an install three minutes, and the answer to the press is a frame that only arrives.
   *
   * What the press may do is not decided here. The backend answers per row — a version tag moved in
   * a definition this app wrote, an install into the tree the built-in browser row came from, or a
   * refusal with the reason — and this window's only job is to ask for one named row and print what
   * comes back on the row it names.
   */
  function updateServer(name: string) {
    dispatch({ type: "mcpUpdateRequested", name });
    connection.current?.send({ type: "mcp.update", name });
  }

  /**
   * The microphone's own control, which means three different things in three states.
   *
   * `voiceToggleCommand` holds the reading; what lives here is the reason there is a reading to
   * hold. While the chip reads "speaking", the person looking at it is watching an assistant that
   * has started reading an answer back to them, and what they want is silence — not a closed
   * microphone. So that one click cuts the sentence, the chip goes back to whatever it said before
   * it ("wake · armed" for most people), and the conversation stays open. Nothing is applied
   * locally: the redraw arrives as the `voice.state` frame the pipeline sends when the sentence
   * unwinds, like every other state change in this window.
   */
  function toggleMic() {
    connection.current?.send(voiceToggleCommand(deriveVoice(stateRef.current)));
  }

  /**
   * Ask for the help (ADR-059). The command carries nothing, and that is the whole design.
   *
   * This window has no Tauri capabilities at all — no shell plugin, no opener plugin, no command —
   * so it cannot name a browser or a path even if it wanted to. The sidecar resolves the help
   * directory from its own folder and hands the index page to the operating system; what comes back
   * is `help.opened` with the path it handed, or `help.refused` with why it could not, and the
   * banner under the bar reports either. A button that only worked when the handover worked, and
   * said nothing when it did not, would be indistinguishable from a click the socket dropped.
   */
  function openHelp() {
    connection.current?.send({ type: "help.open" });
  }

  const busy = isBusy(state);
  const online = state.link.state === "open";
  const coreState = deriveCoreState(state);
  const elapsed = useElapsedSeconds(busy);
  const voice = deriveVoice(state);
  const head = deriveHead(state);
  const tools = deriveTools(state);
  const mcp = deriveMcp(state);
  const delegation = deriveDelegation(state);
  const dream = deriveDream(state);
  const jobs = deriveJobs(state);
  const skills = deriveSkills(state);
  const documents = deriveDocuments(state);
  const queue = deriveQueue(state);
  /**
   * Why the chat's "suggest a skill" control cannot be used, in the words the backend would have used.
   *
   * Three of these are cases the backend refuses outright — a distillation while an answer is being
   * written, one while another is in flight, one over an empty conversation — and each refusal is a
   * round trip that teaches the person nothing they could not have been told. The fourth is the socket:
   * a command sent to no one. So the button is drawn, greyed, and its tooltip says which of the four it
   * is. Nothing here is a guess about the backend's state; each clause reads a value this page was
   * given.
   */
  const distilBlocked =
    skills === null
      ? null
      : !online
        ? "not connected to the backend"
        : skills.distilling
          ? "the model is already reading this conversation"
          : busy
            ? "an answer is being written; the model reads one conversation at a time"
            : state.messages.length === 0
              ? "this conversation has nothing in it to read"
              : null;
  /**
   * Why the "Send to jobs queue" button cannot be used, in a sentence (ADR-202), or null when it
   * can. Note what is deliberately NOT on this list: `busy`. A worker is exactly what you launch
   * while an answer is being written — that is the whole ask — and the provider's single
   * inference slot (ADR-011) serialises the two answers without this page deciding when.
   */
  const queueBlocked =
    queue === null
      ? null
      : draft.trim() === ""
        ? "nothing is written in the box"
        : attachments.length > 0
          ? "files are in the box; the queue takes words only — remove them first"
          : null;
  // One clock for every countdown on screen, asleep unless a card is still inside its deadline.
  const clock = useApprovalClock(state.approvals);
  const awaiting = pendingApprovals(state, clock);

  return (
    <div className="shell">
      <StatusBar
        hello={state.hello}
        health={state.health}
        link={state.link}
        voice={voice}
        canListen={canListen(voice)}
        onToggleMic={toggleMic}
        // A settings patch and not a command: the language is a preference the backend already
        // validates, and it is a live one, so the next sentence spoken is recognised in it and
        // the next answer is read in it without restarting anything.
        onPickLanguage={(language) => patchSettings({ "voice.language": language })}
        // The head/headless switch, sent as a settings patch for the same reason the language is:
        // it is a live field, so the backend answers with the `shell.status` and `browser.status`
        // frames the chip redraws from, and the next command — not the next launch — is the one
        // that changes. One patch, one field, both surfaces: `shell.headless` is the old spelling
        // of the same switch and the backend translates it (ADR-035), so a chip that sent both
        // names would be asking twice for one decision.
        head={head}
        canToggleHead={canToggleHead(head, state.hello?.capabilities.includes("settings") ?? false)}
        onToggleHead={() =>
          head !== null && patchSettings({ "session.headed": !head.headed })
        }
        onOpenSettings={openSettings}
        // The help, next to the settings it explains. Gated on the capability rather than drawn
        // always, because the pages are a directory the package has to carry: a build that shipped
        // without them should not offer a button that answers "no". The backend reports which case
        // this is (`__main__.py` adds "help" only when it found an index page), and the refusal
        // path is still reported in the banner when a build that has the pages cannot hand them to
        // a browser.
        canAskHelp={state.hello?.capabilities.includes("help") ?? false}
        onOpenHelp={openHelp}
        // The About chip, to the right of the help. Gated on the capability the sidecar adds
        // unconditionally (`__main__.py`), so what is being checked is that this process answers
        // `about.*` at all — an older sidecar beside a newer window would otherwise draw a button
        // whose only answer is silence. What the panel can *say* about this build is a separate
        // question, and the panel answers it in words rather than by hiding itself.
        canAskAbout={state.hello?.capabilities.includes("about") ?? false}
        onOpenAbout={openAbout}
        mcp={mcp}
        onOpenServers={openServers}
        canRemember={state.memory !== null}
        onOpenMemory={openMemory}
        dream={dream}
        onOpenDream={openDream}
        // Null when this build has no scheduler at all, which is what keeps the chip from opening a
        // panel that answers nothing. A build that has one and no jobs still gets the chip: the
        // panel behind it is where the first job is written, and hiding the control until something
        // is scheduled would make the first job impossible to create.
        jobs={jobs}
        onOpenJobs={openJobs}
        // The queue, beside the schedule it is not (ADR-202): a schedule is a *when* and a queue
        // is a *who*. Null — and so no chip — when this build has no queue layer at all; a build
        // with the layer and no rows still gets the chip, because the composer's button is what
        // fills this panel and hiding the control until a row exists hides the way to make one.
        queue={queue}
        onOpenQueue={openQueue}
        // Null when this build has no skills layer at all, which is what keeps the chip from opening
        // a panel that answers nothing. A build that has one and no skills still gets the chip: the
        // panel behind it is where the first skill is written, and hiding the control until one
        // exists would make the first skill impossible to write.
        skills={skills}
        onOpenSkills={openSkills}
        // The conversation history, on the chip immediately left of settings. Gated on the capability
        // the sidecar adds only when it has a conversation store (`__main__.py`), so what is being
        // checked is that there is a list to open at all: a build that writes no log has no history to
        // manage, and a chip that opens a drawer saying so is a control that misdescribes the machine.
        canSeeHistory={state.hello?.capabilities.includes("history") ?? false}
        onOpenHistory={openHistory}
        // The documents drawer, on the chip immediately right of history. Null — and so no chip —
        // when this build has no documents layer at all: the hello carries no `documents` field
        // for such a build, which is how a tree without the `[rag]` payload ends up with **no
        // chip** rather than a panel whose one real button can only ever answer a refusal
        // (ADR-162 acceptance, `rag/service.py::documents_capability`). A layer that exists and
        // is switched off still gets the chip: the panel is where the switch sentence lives.
        documents={documents}
        onOpenDocuments={openDocuments}
        onOpenMap={openMap}
        // The security journal, on the chip in the bar's own order. Gated on the capability the
        // sidecar adds only when it has a store to journal into (`__main__.py`, `if store:`), so
        // the check is that a journal could exist at all: a build with no store has no rows to
        // read, and a chip that opens a drawer which can only answer "this build has no grant
        // journal" is a control that misdescribes the machine (ADR-194).
        canSeeSecurity={state.hello?.capabilities.includes("security") ?? false}
        onOpenSecurity={openSecurity}
      />

      {/*
        Outside the stage, so the settings drawer cannot cover either of them. A permission prompt
        that is hidden behind a panel is a prompt that silently times out, and the timeout is the
        answer the user would rather not get; the grant list is in the same place for the same
        reason — a standing permission you have to go looking for is one you will not revoke.

        One wrapper rather than two grid children, because the shell's grid pins this band to line
        2 (see `.shell` in theme.css): two children in one line would paint on top of each other.
      */}
      <div className="notices">
        <ApprovalCard cards={awaiting} now={clock} onDecide={decide} />
        <GrantsBar grants={state.grants} online={online} onRevoke={revokeGrant} />
        {/*
          The queue's announcements (ADR-202), in the band no drawer can cover — the same reason
          the approval cards live out here: a popup a panel hides is a popup that goes unseen, and
          this one exists to be SEEN. It announces and answers nothing: a job waiting on a tool
          approval is answered by the card above it, never by this strip, and dismissing it
          silences this window's shout without touching the row.
        */}
        <QueueBanner
          notices={state.queueNotices}
          onShow={openQueue}
          onOpenConversation={loadConversation}
          onDismiss={(queueId) => dispatch({ type: "dismissQueueNotice", queue_id: queueId })}
        />
      </div>

      <div className="stage">
        <CoreView
          coreState={coreState}
          detail={coreDetail(state, elapsed)}
          coreStyle={coreStyle}
          onCoreStyle={pickCoreStyle}
          registerHandle={registerCore}
        />

        {/*
          Under the core, in the same column: the engine's own readings of the hardware it is
          running on. It is a readout and not a control, so it has no handler — and it draws
          nothing at all until a `perf.status` frame arrives, because a gauge for a number nobody
          measured is a claim about the machine this build did not make.
        */}
        <PerfPanel perf={derivePerf(state)} />

        <section className="conversation-panel">
          {state.failure ? (
            <div className="banner" role="alert">
              <span>
                <b>{state.failure.code}</b> — {state.failure.message}
              </span>
              {state.failure.retryable ? (
                <Tipped
                  id={tipId("banner_retry")}
                  text={
                    "Sends the last message again, exactly as it was sent. The transcript is not " +
                    "written twice: a turn that failed never became an answer. The backend decides " +
                    "whether a failure is worth retrying at all — a refused input is not, and this " +
                    "button does not appear when it says so."
                  }
                >
                  <button type="button" onClick={retry}>
                    retry
                  </button>
                </Tipped>
              ) : null}
              <Tipped
                id={tipId("banner_failure_dismiss")}
                text={
                  "Clears this line and keeps everything else: the conversation, the failed turn, " +
                  "and the settings that caused it. Clearing a report undoes nothing, and nothing " +
                  "here retries or repairs on your behalf."
                }
              >
                <button type="button" onClick={() => dispatch({ type: "clearFailure" })}>
                  dismiss
                </button>
              </Tipped>
            </div>
          ) : null}

          {online && state.health?.state === "degraded" ? (
            <div className="banner warn" role="status">
              <span>The inference server is reachable but has no model loaded.</span>
            </div>
          ) : null}

          {/*
            A microphone that failed says why, in the backend's own words. It is not
            dismissible and that is correct: it is state, not a message, and it clears when
            the next `voice.state` frame arrives — which, since state frames are never
            replayed, also means a reconnect does not resurrect a fault from a process that
            is gone.
          */}
          {voice?.detail && voice.state === "error" ? (
            <div className="banner" role="alert">
              <span>
                <b>microphone</b> — {voice.detail}
              </span>
            </div>
          ) : null}

          {/* A recoverable hiccup: the recogniser died or timed out, the capture did not. */}
          {voice?.detail && voice.state !== "error" ? (
            <div className="banner warn" role="status">
              <span>{voice.detail}</span>
            </div>
          ) : null}

          {/*
            Where the last conversation went. The transcript below is empty either way, so
            without this the boundary would read as a wipe: the rows are in the store, and the
            consolidation pass is what reads them. A refusal paints the transcript unchanged
            and says so in the same place the click was made.
          */}
          {state.conversation ? (
            <div
              className={state.conversation.kind === "refused" ? "banner warn" : "banner"}
              role={state.conversation.kind === "refused" ? "alert" : "status"}
            >
              <span>
                {state.conversation.kind === "refused" ? (
                  <>
                    <b>{state.conversation.action === "load" ? "not opened" : "not started"}</b> —{" "}
                    {state.conversation.problem}
                  </>
                ) : state.conversation.kind === "loaded" ? (
                  <>
                    <b>opened an older conversation</b> —{" "}
                    {state.conversation.loadedMessages ?? 0} message(s) in it
                    {state.messages.length < (state.conversation.loadedMessages ?? 0)
                      ? `, of which the last ${state.messages.length} are painted here`
                      : ", all of them painted here"}
                    . The conversation you were in is kept — its row in the history list opens it
                    again.
                    {state.conversation.cancelledTurn
                      ? " An answer that was still running was stopped first."
                      : ""}
                  </>
                ) : (
                  <>
                    <b>new conversation</b> —{" "}
                    {state.conversation.closedMessages > 0
                      ? `${state.conversation.closedMessages} message(s) from the previous one are kept for consolidation`
                      : "nothing to close; this conversation was already empty"}
                    {state.conversation.cancelledTurn
                      ? " — an answer that was still running was stopped with it"
                      : ""}
                  </>
                )}
              </span>
              <Tipped
                id={tipId("banner_conversation_dismiss")}
                text={
                  state.conversation.kind === "loaded"
                    ? "Clears this line only. Nothing was written and nothing was deleted: the " +
                      "conversation you were in is still in the history list, and its row there " +
                      "opens it again."
                    : "Clears this line only. The conversation that was closed stays closed and its " +
                      "messages stay in the store for the consolidation pass to read — this button " +
                      "cannot reopen or undo a conversation, it only stops repeating where it went."
                }
              >
                <button type="button" onClick={() => dispatch({ type: "clearConversationNotice" })}>
                  dismiss
                </button>
              </Tipped>
            </div>
          ) : null}

          {/*
            The help, reported rather than assumed (ADR-059). Both outcomes land in the same place,
            because both are answers to a click: the handover to the operating system either
            happened — in which case the path is printed, so a person whose browser opened something
            unexpected knows which file it was — or it did not, in which case the words are the
            backend's own and not a guess made here about a machine this page cannot see.

            Dismissible either way. It is a moment rather than state, so it is also replaced by the
            next click; the dismiss is there for the case where the moment is over and the banner is
            not, which is what a refusal on a machine with no browser associated with HTML files is.
          */}
          {state.help ? (
            <div
              className={state.help.kind === "refused" ? "banner warn" : "banner"}
              role={state.help.kind === "refused" ? "alert" : "status"}
            >
              <span>
                {state.help.kind === "refused" ? (
                  <>
                    <b>help not opened</b> — {state.help.detail}
                  </>
                ) : (
                  <>
                    <b>help</b> — handed to your browser: {state.help.detail}
                  </>
                )}
              </span>
              <Tipped
                id={tipId("banner_help_dismiss")}
                text={
                  "Clears this line. It does not close the help — that page belongs to your browser " +
                  "now, and this application cannot reach it."
                }
              >
                <button type="button" onClick={() => dispatch({ type: "clearHelpNotice" })}>
                  dismiss
                </button>
              </Tipped>
            </div>
          ) : null}

          {/*
            The save answers, said rather than assumed (ADR-191). Both postures land in the
            same banner because both are answers to a press: the sidecar either wrote the file
            the person's own hand named, in which case the path and the byte count are the
            backend's own measurement AT the write, or the dialog closed without choosing,
            which is the person answering and not a failure. The faults this press can meet —
            no dialog in the build, bytes that sniff as no picture, an OS that refuses the
            write — never reach this banner; they arrive as `command.failed` and the banner
            below already speaks for every one of them.
          */}
          {state.pictureSaved ? (
            <div className="banner" role="status">
              <span>
                <b>picture</b> — {state.pictureSaved.sentence}
              </span>
              <Tipped
                id={tipId("banner_picture_saved_dismiss")}
                text={
                  "Clears this line. It writes nothing and removes nothing: a file the dialog " +
                  "wrote stays exactly where it was written."
                }
              >
                <button type="button" onClick={() => dispatch({ type: "clearPictureSaved" })}>
                  dismiss
                </button>
              </Tipped>
            </div>
          ) : null}

          {/*
            ADR-074: the calls are handed to the transcript as well as to the activity list, because a
            picture belongs inside the answer it was taken for. The reducer opens that answer's box when
            the first picture of a turn arrives, so there is always a box to put it in for a
            conversation turn — and `ToolActivity` keeps the pictures of the turns that have none.
          */}
          {/*
            A command that was refused, or that the backend faulted on, rather than dropped (ADR-079).
            This is the frame for the cases no other refusal frame covers — a message that never parsed,
            a handler that raised something nobody predicted — and the reason it is a banner of its own
            is that none of them has a turn to attach a failure to. A person who pressed a button and
            saw nothing has no way to tell "refused" from "the click never landed", and the second one
            gets clicked again.
          */}
          {state.commandFault ? (
            <div className="banner warn" role="alert">
              <span>
                <b>{state.commandFault.command}</b> — {state.commandFault.reason}
              </span>
              <Tipped
                id={tipId("banner_command_fault_dismiss")}
                text={
                  "Clears this line. The command was already refused and nothing was changed, so this " +
                  "cannot make it run — the reason is here rather than in a log."
                }
              >
                <button type="button" onClick={() => dispatch({ type: "clearCommandFault" })}>
                  dismiss
                </button>
              </Tipped>
            </div>
          ) : null}

          <Conversation
            messages={state.messages}
            calls={state.toolCalls}
            truncated={state.transcriptTruncated}
            dropped={state.droppedMessages}
            gap={state.replayGap}
            thinkingShown={thinkingShown}
            onToggleThinking={toggleThinking}
            // Which wall clock the timestamps are spelled on (ADR-136). Read off the rows rather than
            // kept as a page preference: the process is what runs on this clock, and it is the one that
            // knows whether the name resolves. No rows yet — the drawer has never opened — is the
            // machine's own, which is what this page printed before the section existed.
            clock={readAppClock(state.settings)}
            // The enlarged picture's `save…` button (ADR-191), handed to every picture in
            // the transcript — answer's and tool's alike.
            onSavePicture={savePicture}
          />

          {/*
            The recogniser's own score, shown rather than smoothed over. Measured on this
            machine, synthesised speech replayed through the installed recogniser scored 0.54 to
            0.69, so a transcript rendered as plain text would read as more certain than it is.

            The engine is named next to it because there are now two of them and their numbers
            are not the same measurement: System.Speech reports a lattice score and Whisper
            reports exp(avg_logprob). A panel that printed "72% confidence" without saying which
            tool produced it would be inviting a comparison that means nothing.
          */}
          {state.heard ? (
            <div className="voice-note" role="status">
              <span>heard “{state.heard.text}”</span>
              <span>
                {state.heard.confidence != null
                  ? `${Math.round(state.heard.confidence * 100)}% confidence`
                  : "no confidence given"}
              </span>
              {state.heard.engine ? <span>by {state.heard.engine}</span> : null}
              {state.heard.language ? <span>{state.heard.language}</span> : null}
              {state.heard.truncated ? <span>audio was cut off</span> : null}
              {state.heard.latency_ms != null ? <span>{state.heard.latency_ms} ms</span> : null}
            </div>
          ) : null}

          <ToolActivity
            calls={state.toolCalls}
            messages={state.messages}
            // How many older calls this window has dropped off the list. Without it the hidden line
            // can only count the rows still on screen, and a conversation with forty calls that shows
            // twelve says "12" as if that were the conversation's total.
            dropped={state.droppedToolCalls}
            shown={activityShown}
            onToggleShown={toggleActivity}
            // Same save route for the pictures whose turn has no answer box (ADR-191).
            onSavePicture={savePicture}
          />

          <Composer
            value={draft}
            onChange={setDraft}
            onSubmit={submit}
            onStop={stop}
            onNewConversation={newConversation}
            // The conversation → skill step, from where the conversation is. `skills === null` means
            // this build has no skills layer, and then the control is not drawn at all.
            onDistilSkill={distilFromConversation}
            canDistil={skills !== null}
            distilBlocked={distilBlocked}
            // The queue hand-off (ADR-202). `queue === null` means this build has no queue layer,
            // and then the button is not drawn at all — the same capability law as `canDistil`.
            canQueue={queue !== null}
            queueBlocked={queueBlocked}
            onSendToQueue={sendToQueue}
            busy={busy}
            online={online}
            // A file still on its way to the backend is a message that would go out without it, so
            // Send waits for the upload rather than dropping the chip on the floor.
            canSend={online && draft.trim().length > 0 && !attachments.some((item) => item.state === "uploading")}
            attachments={attachments}
            onPickFiles={pickFiles}
            onRemoveAttachment={removeAttachment}
            notice={attachNotice}
            thinkingShown={thinkingShown}
            onToggleThinking={toggleThinking}
            reasoningEffort={reasoningEffort}
            reasoningOptions={reasoningEffortOptions}
            onReasoningEffort={pickReasoningEffort}
          />
        </section>

        {/*
          The drawers are mutually exclusive by construction: only one is rendered at a time,
          because two panels over one transcript is a screen where nothing can be read. The openers
          close the others, and the guards below are the same rule stated twice rather than a second
          opinion — a panel that opened over another would be a bug the layout would have to hide
          instead of a state the app could not reach.
        */}
        {/* Inside the stage, so the drawer covers the transcript and not the status bar. */}
        {showSettings ? (
          <SettingsPanel
            settings={state.settings}
            notice={state.settingsNotice}
            restarting={state.settingsRestarting !== null}
            tools={tools}
            online={online}
            onPatch={patchSettings}
            onRestart={restartForSettings}
            llmTest={state.llmTest}
            llmTesting={state.llmTesting}
            ragTest={state.ragTest}
            ragTesting={state.ragTesting}
            onTestLlm={testLlmConnection}
            onTestRag={testRagConnection}
            onDismissNotice={() => dispatch({ type: "clearSettingsNotice" })}
            onClose={closeSettings}
          />
        ) : null}

        {showServers && !showSettings && !showHistory && !showDocuments && !showMap && !showSecurity ? (
          <McpPanel
            panel={mcp}
            delegation={delegation}
            online={online}
            canAdd={canOwnServers(state)}
            canSearch={canSearchRegistry(state)}
            canBundles={canInstallBundles(state)}
            onAdd={addServer}
            onAddRemote={addRemoteServer}
            onInstallBundle={installBundle}
            onSearch={searchRegistry}
            onRemove={removeServer}
            onUpdate={updateServer}
            onDismissUpdate={() => dispatch({ type: "clearMcpUpdate" })}
            onSetEnabled={setServerEnabled}
            onSetHead={setServerHead}
            onSetLimits={setServerLimits}
            onSetDismissed={setServerDismissed}
            onSetTool={setToolEnabled}
            onGrantTool={grantTool}
            onSetClassify={setClassify}
            canClassify={canClassifyTools(state)}
            // The two lists a grant writes, read off the settings rows rather than guessed at: each
            // row carries the value this process runs with, the value the next launch would run
            // with, and whether a patch may name it at all (ADR-051). The panel needs all three to
            // say which of its four sentences a code-execution row is in.
            registerRow={state.settings.find((row) => row.path === "mcp.register_tools") ?? null}
            allowRow={state.settings.find((row) => row.path === "permissions.allow") ?? null}
            // And the classification table a tier write stages into (ADR-157): same three facts,
            // one mapping value whose keys are `<server>:<tool>` rather than two lists.
            classifyRow={state.settings.find((row) => row.path === "mcp.classify") ?? null}
            restarting={state.settingsRestarting !== null}
            onRestart={restartForSettings}
            onRefresh={refreshServers}
            onDismissNotice={() => dispatch({ type: "clearMcpNotice" })}
            onClose={closeServers}
          />
        ) : null}

        {showMemory &&
        !showSettings &&
        !showServers &&
        !showSkills &&
        !showHistory &&
        !showDocuments &&
        !showMap &&
        !showSecurity ? (
          <MemoryPanel
            memory={state.memory}
            dream={dream}
            online={online}
            onRemember={remember}
            onCorrect={correct}
            onForget={forget}
            onResolve={resolve}
            onSearch={searchMemory}
            onRunDream={runDream}
            onPatch={patchSettings}
            onOpenDream={openDream}
            onClose={closeMemory}
          />
        ) : null}

        {showDream &&
        !showSettings &&
        !showMemory &&
        !showServers &&
        !showSkills &&
        !showHistory &&
        !showDocuments &&
        !showMap &&
        !showSecurity ? (
          <DreamPanel
            dream={dream}
            online={online}
            onRun={runDream}
            onCancel={cancelDream}
            onDecide={decideDream}
            onRefresh={refreshDream}
            onPatch={patchSettings}
            autoCommitRow={state.settings.find((row) => row.path === "dream.auto_commit") ?? null}
            restarting={state.settingsRestarting !== null}
            onRestart={restartForSettings}
            onClose={closeDream}
          />
        ) : null}

        {showJobs &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showSkills &&
        !showHistory &&
        !showDocuments &&
        !showMap &&
        !showSecurity ? (
          <JobsPanel
            jobs={jobs}
            online={online}
            clock={readAppClock(state.settings)}
            onCreate={createJob}
            onUpdate={updateJob}
            onDelete={deleteJob}
            onRun={runJob}
            onCancelRun={cancelJobRun}
            onRefresh={refreshJobs}
            onPatch={patchSettings}
            onClose={closeJobs}
          />
        ) : null}

        {/*
          The skills, next to the schedule and the memory they are injected above. It is in the stage
          for the same reason the others are — a drawer over the transcript, not over the status bar —
          and the approval cards stay outside it, because a skill is never an approval and a card that
          hides behind this panel would time out unseen.
        */}
        {showSkills &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showJobs &&
        !showHistory &&
        !showDocuments &&
        !showMap &&
        !showSecurity ? (
          <SkillsPanel
            skills={skills}
            online={online}
            onCreate={createSkill}
            onUpdate={updateSkill}
            onDelete={deleteSkill}
            onDistil={distilSkill}
            onDiscardProposal={() => {
              // The draft and the words typed into it are one thing, so dropping the draft drops
              // the corrections with it instead of leaving them keyed to an id nothing holds.
              setSkillProposalEdits(null);
              dispatch({ type: "clearSkillsProposal" });
            }}
            onSaveProposal={() => dispatch({ type: "skillProposalSaveRequested" })}
            proposalEdits={skillProposalEdits}
            onProposalEdits={setSkillProposalEdits}
            onSearch={searchSkills}
            onInstall={installSkill}
            onUpdateSource={updateSkillSource}
            onDismissSearch={() => dispatch({ type: "clearSkillsSearch" })}
            onRefresh={refreshSkills}
            onDismissNotice={() => dispatch({ type: "clearSkillsNotice" })}
            onClose={closeSkills}
          />
        ) : null}

        {/*
          The Documents drawer (ADR-162), between the skills and the About panel. It sits over the
          transcript like every other drawer, and the approval cards stay outside it for the same
          stated reason — a walk is never an approval, and a card that hides behind this panel
          would time out unseen. Two things make this drawer's place in the guard chain worth a
          sentence: it can open while a walk runs — started in *another* window, which is why the
          state rides the surface rather than any local flag — and its one destructive-looking
          control deletes derived data only, never the person's files, which is the law the panel
          prints over its own delete button rather than leaving it to be inferred.
        */}
        {showDocuments &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showJobs &&
        !showSkills &&
        !showAbout &&
        !showHistory &&
        !showMap &&
        !showSecurity ? (
          <DocumentsPanel
            documents={documents}
            online={online}
            onAddSource={documentsAddSource}
            onRemoveSource={documentsRemoveSource}
            onIndex={documentsIndex}
            onWalkAll={documentsWalkAll}
            onStop={documentsStop}
            onListFiles={documentsListFiles}
            // The shown folder's second `files` press hides its page (ADR-168): the page was
            // never replayed and is never carried in `documents.state`, so hiding it is a local
            // `clearDocumentsFiles` — this window forgetting — and no command goes out.
            onClearFiles={() => dispatch({ type: "clearDocumentsFiles" })}
            // The browse button asks the sidecar for the native folder dialog (ADR-172); the
            // answer is a `documents.pick_folder` frame the reducer holds as one inert slot, and
            // the add press clears it the same 168 way — this window forgetting its sentence
            // about a dialog it closed, with no server-side truth to undo.
            onPickFolder={documentsPickFolder}
            onClearPick={() => dispatch({ type: "clearDocumentsPick" })}
            onUpdateFile={documentsUpdateFile}
            onRemoveFile={documentsRemoveFile}
            onRefresh={refreshDocuments}
            onPatch={patchSettings}
            enabledRow={state.settings.find((row) => row.path === "documents.enabled") ?? null}
            restarting={state.settingsRestarting !== null}
            onRestart={restartForSettings}
            onClose={closeDocuments}
          />
        ) : null}

        {/*
          The corpus map, the tenth drawer (ADR-170, a galaxy sky since ADR-180). It draws
          geometry this backend computed — one star per indexed file, links where the vectors
          actually agree — and its one press hands a file to the person's own application
          association, which is why the panel prints the hand-off sentence rather than claiming
          a window appeared, and why no probe or test ever presses a star. The ask rides every
          open: this is a page-shaped answer, never replayed, so freshness comes from re-asking
          rather than from a buffer.
        */}
        {showMap &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showJobs &&
        !showSkills &&
        !showAbout &&
        !showHistory &&
        !showDocuments &&
        !showSecurity ? (
          <MapPanel
            online={online}
            map={documents?.map ?? null}
            progress={documents?.progress ?? null}
            // ADR-193: the drawer's wait is page bookkeeping on the skills-view shape — the
            // `?? false` is the no-documents-layer posture (`deriveDocuments` answers null
            // then), where no ask can stand at all.
            rebuilding={documents?.rebuilding ?? false}
            expanded={mapExpanded}
            onToggleExpanded={() => setMapExpanded((was) => !was)}
            onOpenFile={documentsOpenFile}
            onAsk={(ask) => {
              // One read, four parameters (ADR-174 grew three, ADR-178 the floor). The
              // panel hands an options object and this adapter forwards it whole: an
              // undefined field drops out of the bytes,
              // because `send` is `JSON.stringify` (connection.ts:103) and JSON.stringify
              // omits undefined-valued keys — read at the door, not assumed. So the chip's
              // bare ask and a panel ask that typed nothing stay the same one-frame
              // `{type:"documents.map"}` 171 pinned byte-identical, and the panel's number,
              // keywords or projection ride only when the person's hand put them there.
              //
              // E4 epoch guard (2026-11-12 audit): the remembered ask goes in BEFORE the
              // send, so a frame can never be judged against the PREVIOUS press's memory —
              // the remembered pair is what the fold weighs the frame's own receipts against.
              dispatch({
                type: "mapAsk",
                query: ask.query ?? "",
                minCosine: ask.minCosine ?? null,
              });
              connection.current?.send({
                type: "documents.map",
                max_nodes: ask.maxNodes,
                query: ask.query,
                layout: ask.layout,
                min_cosine: ask.minCosine,
              });
            }}
            onClose={closeMap}
          />
        ) : null}

        {/*
          The About drawer, last in the stage and first in the reading order of the two chips that
          open it (ADR-071). It changes nothing and sends nothing, so unlike every other drawer here
          it has no notice to dismiss and no command to wait on: the one thing it can do to the
          machine is hand a markdown file to the operating system, and that outcome is reported in
          the drawer that made the request.
        */}
        {showAbout &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showJobs &&
        !showSkills &&
        !showHistory &&
        !showDocuments &&
        !showMap &&
        !showSecurity ? (
          <AboutPanel
            about={state.about}
            report={state.aboutReport}
            online={online}
            onRefresh={openAbout}
            onOpenReport={() => connection.current?.send({ type: "about.open_report" })}
            onClose={closeAbout}
          />
        ) : null}

        {/*
          The conversation history, last in the stage. It is the only drawer here whose rows are the
          person's own words rather than a configuration, which is why its two destructive-looking
          controls are the two the backend also guards: the export writes a file this build chose, and
          the delete is refused outright for the conversation being typed into. Neither one is decided
          by the page — the drawer offers, the store answers, and the sentence it answers with is
          printed over the list that repaints behind it.
        */}
        {showHistory &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showJobs &&
        !showSkills &&
        !showAbout &&
        !showDocuments &&
        !showMap &&
        !showSecurity ? (
          <HistoryPanel
            history={state.history}
            online={online}
            onDelete={deleteConversation}
            onExport={exportConversation}
            onLoad={loadConversation}
            onRefresh={refreshHistory}
            onShowMore={showMoreHistory}
            onClose={closeHistory}
          />
        ) : null}
        {/*
          The security journal, the eleventh drawer (ADR-194). It reads two append-only tables and
          writes neither: this page has no way to journal a press or delete a row, so its only
          press is the re-read, and the panel prints the backend's own `since` rather than a date it
          derived itself. It joins the guard chain last for the same reason the tenth did — the
          zeroing in the gestures is what makes the drawers exclusive, and the guard is the backstop
          under that, not the mechanism.
        */}
        {showSecurity &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showJobs &&
        !showSkills &&
        !showAbout &&
        !showHistory &&
        !showDocuments &&
        !showMap ? (
          <SecurityPanel
            security={state.security}
            grants={state.grants}
            online={online}
            onRefresh={refreshSecurity}
            onShowMore={showMoreSecurity}
            onClose={closeSecurity}
          />
        ) : null}
        {/*
          The Jobs queue, the twelfth drawer (ADR-202), joins the guard chain last for the same
          stated reason the tenth and eleventh did: the zeroing in the gestures is what makes the
          drawers exclusive, and the guard is the backstop under that. Its one control that changes
          the machine without a second click is the worker ceiling — a live settings patch, landing
          on the engine's next decision and not on a restart (ADR-200's posture again). Its
          destructive control is the one the backend also guards: removal takes the worker's
          conversation with it, §6's way, and a running row is refused until it is cancelled.
        */}
        {showQueue &&
        !showSettings &&
        !showMemory &&
        !showDream &&
        !showServers &&
        !showJobs &&
        !showSkills &&
        !showAbout &&
        !showHistory &&
        !showDocuments &&
        !showMap &&
        !showSecurity ? (
          <JobsQueuePanel
            queue={queue}
            online={online}
            onCancel={cancelQueueJob}
            onRemove={removeQueueJob}
            onRefresh={refreshQueue}
            onLoad={loadConversation}
            onPatch={patchSettings}
            onClose={closeQueue}
          />
        ) : null}
        {/*
          The close-time ask (ADR-150) sits over everything a close gesture can leave open: z-index
          10 is above every drawer (5), the approval cards (6) and the message bubbles (9), and
          below the picture lightbox (20), which this never opens over. It renders from App rather
          than from a panel because the waiting set belongs to the process, not to the drawer:
          closing `jobs` with a staged `llm.engine` raises this ask, and no panel but the settings
          one could have known that.
        */}
        {/* The guard re-checks what the effect above reconciles: visibility is decided from the
            live flags and rows, so the ask goes away on the same frame the subject does, without
            waiting for the effect's follow-up commit to paint an ask about nothing. */}
        {closeAsk && !askGone(closeAsk.panel, openPanels, state.settings) ? (
          <RestartAsk
            panel={closeAsk.panel}
            rows={waitingRows(state.settings)}
            online={online}
            restarting={state.settingsRestarting !== null}
            onRestart={answerCloseAskRestart}
            onNotNow={answerCloseAskLater}
          />
        ) : null}
      </div>
    </div>
  );
}

function coreDetail(state: MaximusState, elapsed: number): string {
  if (state.link.state !== "open") {
    return state.link.detail ?? "opening a session with the local backend";
  }
  if (state.health?.state === "offline") {
    return state.health.detail
      ? `inference server unreachable (${state.health.detail})`
      : "inference server unreachable";
  }
  if (state.phase === "queued") return "the model is finishing another request";
  if (state.activeTurnId) return `${elapsed.toFixed(1)}s`;
  if (state.health?.model) return "ready";
  return "";
}

/**
 * The clock the approval countdowns are drawn from, ticking only while one of them still needs it.
 *
 * `pendingApprovals(state, now)` is called with the value this returns, so the moment the buttons
 * disappear is the moment the card stops being answerable — not a moment the component decided on
 * its own.
 *
 * Which cards count as needing it is therefore the same test, and for the same reason: undecided
 * **and** inside its deadline. A card whose answer frame never arrived — a socket that dropped it, a
 * backend that expired the request while this window was away — keeps `decision` undefined for the
 * rest of the session. A clock that woke for undecided cards alone would never go back to sleep over
 * one: a timer, and a repaint of the WebGL core, every half second forever, for a card that left the
 * screen when its deadline passed. The deadline is what makes the loop end by itself.
 *
 * Waking re-reads the instant rather than resuming the one the last card left behind. A clock
 * that resumes asleep paints a countdown *longer* than the deadline it counts down to: the
 * first card after a gap would open claiming eleven seconds on an eight-second question.
 */
function useApprovalClock(cards: ApprovalView[]): number {
  const [now, setNow] = useState(() => Date.now());
  const awake = cards.some((card) => card.decision === undefined && card.deadlineAt > now);
  useEffect(() => {
    if (!awake) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(timer);
  }, [awake]);
  return now;
}

/** Ticks a visible elapsed counter, but only while a turn is actually running. */
function useElapsedSeconds(active: boolean): number {
  const [seconds, setSeconds] = useState(0);
  const started = useRef<number>(0);

  useEffect(() => {
    if (!active) {
      setSeconds(0);
      return;
    }
    started.current = performance.now();
    const timer = setInterval(() => {
      setSeconds((performance.now() - started.current) / 1000);
    }, 200);
    return () => clearInterval(timer);
  }, [active]);

  return seconds;
}
