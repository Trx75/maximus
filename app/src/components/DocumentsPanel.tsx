import { useEffect, useRef, useState } from "react";
import type {
  DocumentsFileRow,
  DocumentsSourceSummary,
  SettingDescription,
} from "../lib/protocol";
import type { DocumentsView } from "../state/reducer";
import { Tipped, tipId } from "./InfoTip";

/**
 * The corpus a person pointed this machine at, what every walk did, and what the collection
 * currently holds (ADR-162).
 *
 * Five rules this panel is built to keep:
 *
 * * **Nothing is applied locally.** Every control sends a command and waits for the
 *   `documents.state` / `documents.files` frame that answers it, so a row never shows a source the
 *   backend refused or a count it did not produce — the same discipline every other drawer keeps,
 *   and the reason `App.tsx`'s senders are bare `send()` calls.
 * * **The corpus law is printed over the control that could break it.** This person's correction —
 *   the throwaway is the Qdrant collection, never the files — is not a comment in a file nobody
 *   reads at the moment of danger; the remove button's armed state says in words that files stay
 *   on disk and only rows and vectors go.
 * * **A refusal is shown, not smoothed.** `problem` is the backend's own sentence (the service's
 *   refusal strings, `rag/service.py`) and reaches the page unchanged, because those sentences
 *   name the fix — press Stop, switch `rag.enabled`, run `uv sync --extra rag`.
 * * **A walk is minutes to tens of minutes.** The measured corpus cost (ADR-161: ~547 s extraction
 *   plus 16.5 min embedding) puts this panel in `dream`-panel territory: one root walks at a time,
 *   Stop waits on a file boundary with a 120 s worst case (the extractor wall ADR-161 measured),
 *   and `documents.progress` is the only thing that moves while it runs.
 * * **Points counted is a different sentence from points zero.** `points_count` is absent until a
 *   count has been taken since this process started; `0` is a fact about the collection. The two
 *   draw differently.
 * * **The night clock states three separate facts, not one "armed" claim** (ADR-165).
 *   `[documents].enabled` (the restart-required master switch, staged and said beside its staged
 *   row), `[documents].schedule` (an hour that may be set and never arrive), and `next_run_at`
 *   (the instant the running clock itself planned) have different fixes and different meanings;
 *   the block says each in its own sentence and paints a next-walk time only when the clock put
 *   one up — never a time computed here from the hour.
 */
interface Props {
  /**
   * Null when this build has no documents layer at all — a different sentence from
   * `enabled: false`, which means the layer exists and `[rag].enabled` switched it off.
   * See `deriveDocuments` and `documents_capability` in `backend/maximus/rag/service.py`.
   */
  documents: DocumentsView | null;
  online: boolean;
  onAddSource: (root: string) => void;
  onRemoveSource: (root: string) => void;
  onIndex: (root: string) => void;
  /** Walk every declared folder in one press (ADR-166): the night clock's fire loop with a
   *  hand on it. Each root goes through the same `documents.index` walk, in listed order. */
  onWalkAll: () => void;
  onStop: (root: string) => void;
  /** Asks for a page of file rows — `documents.list` with `root` set for one folder's page,
   *  or with `query` set for the folder-agnostic search across **every** indexed file
   *  (ADR-167); with a query the backend ignores the root half entirely. */
  onListFiles: (root: string, query?: string) => void;
  /** Hides the currently-shown page — the second press on the `files` button of the folder whose
   *  page is up (ADR-168). Local action, no command: the page is never replayed and never carried
   *  in `documents.state`, so the backend has no page-state this press could change. */
  onClearFiles: () => void;
  /** Ask the backend to open the person's own native folder dialog (ADR-172) — the browse button
   *  that replaced the typed path box. The dialog lives in the sidecar because an absolute path
   *  can never come out of this webview; the press answers a `documents.pick_folder` frame and
   *  writes nothing by itself. */
  onPickFolder: () => void;
  /** Forget this window's pending pick (ADR-172) — used by the add press, so a sentence about a
   *  folder that is now a roster row does not linger beside it. Local action, no command: the
   *  pick changed nothing on the server; 168's forgetting law restated for the new slot. */
  onClearPick: () => void;
  /** Re-walks ONE indexed file (ADR-167). `query` is the page the press was made from, so
   *  the fresh page that rides back is the one in view. */
  onUpdateFile: (path: string, query?: string) => void;
  /** Forgets ONE row and deletes that path's vectors — never the file (ADR-167). */
  onRemoveFile: (path: string, query?: string) => void;
  onRefresh: () => void;
  /** The night clock's options send settings patches, like the dream panel's schedule does
   *  (ADR-165): the hour, the idle gate and the catch-up box are live fields the running clock
   *  adopts and repaints through `documents.state`; only `[documents].enabled` stages. */
  onPatch: (patch: Record<string, unknown>) => void;
  /**
   * The `documents.enabled` row as the settings layer reports it, or null before the first
   * `session.hello`. The surface says whether the running process holds a night clock; this row
   * is the only thing that says whether a change to that is *staged* for the next launch, and
   * only the settings layer holds a staged value — the same split `DreamPanel` keeps for
   * `dream.auto_commit`.
   */
  enabledRow: SettingDescription | null;
  /** A `settings.restarting` frame has arrived, so the restart this panel offered is spent. */
  restarting: boolean;
  /** Ask for the restart that adopts what is staged (ADR-051). The panel never restarts by itself. */
  onRestart: () => void;
  onClose: () => void;
}

/**
 * The door's own number, worn at the panel (E1 fix, 2026-11-12 audit). This used to mirror the OS
 * path ceiling (32 767) while every documents command in `events.py` refuses `root` at
 * `Field(max_length=4096)` — so a pick deep enough to pass the panel was still pressable, and the
 * press could only come back as a refusal sentence. 173's second-gate law: a control that can
 * offer what the wire refuses is a control that lies. The wire's ceiling is the tighter one here,
 * so the wire's ceiling is what the gate wears; both sides are pinned in the test file, so this
 * number cannot silently drift from the door again.
 */
const ROOT_LIMIT = 4_096;

/**
 * The counters a walk or a source row carries, said as one line.
 *
 * The same six numbers appear on `documents.state`'s per-source counts, on `last_run`, and on every
 * `documents.progress` frame; spelling the sentence once keeps the three from drifting apart the
 * way two hand-written variants would.
 */
function countLine(counts: {
  indexed: number;
  failed: number;
  skipped: number;
  chunks: number;
}): string {
  return `${counts.indexed} indexed · ${counts.failed} failed · ${counts.skipped} skipped · ${counts.chunks} chunks`;
}

/**
 * The last walk, in its own numbers and its own outcome words.
 *
 * `stopped` is an outcome, not a failure — the person pressed Stop and the walk came to a file
 * boundary — and `fatal` means the run never started at all, so neither reads as a green row.
 */
function lastRunLine(run: NonNullable<DocumentsView["lastRun"]>): string {
  if (run.fatal !== "") return `last walk did not start: ${run.fatal}`;
  const outcome = run.stopped ? "stopped at a file boundary" : "finished";
  return (
    `last walk ${run.root} ${outcome} — ${run.seen} seen, ${run.indexed} indexed, ` +
    `${run.unchanged} unchanged, ${run.skipped} skipped, ${run.retired} retired, ` +
    `${run.chunks} chunks, ${run.failures} failures · ${run.finished_at} UTC`
  );
}

/**
 * What the `documents` capability word on the hello frame means when the view is null: the layer
 * is not in this build's hello at all, which is a different fact from "off" and a different fix
 * from the restart sentence.
 */
export function DocumentsPanel({
  documents,
  online,
  onAddSource,
  onRemoveSource,
  onIndex,
  onWalkAll,
  onStop,
  onListFiles,
  onClearFiles,
  onPickFolder,
  onClearPick,
  onUpdateFile,
  onRemoveFile,
  onRefresh,
  onPatch,
  enabledRow,
  restarting,
  onRestart,
  onClose,
}: Props) {
  /** The one remove button currently armed; paths are unique keys, so one id is enough. */
  const [armed, setArmed] = useState<string | null>(null);
  /**
   * The one **file** remove currently armed (ADR-167) — a separate slot from the folder's,
   * because they arm different sentences ("rows and vectors" vs "this row and its vectors")
   * and one panel should never be double-armed asking two different questions.
   */
  const [armedFile, setArmedFile] = useState<string | null>(null);
  /** The search box's text as typed. The list it produces is driven by the frame — the
   *  `documents.files` page echoes the query it answered (ADR-167) — and the heading reads
   *  that echo, never this text; the box just keeps what the person typed. */
  const [search, setSearch] = useState("");
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // A path being typed swallows Escape to abandon the edit; only an Escape that reaches the
      // panel itself closes it. Same rule as the jobs and server drawers.
      const target = event.target;
      // TWO typed boxes live in this drawer (E5, 2026-11-12 audit, fixing the post-172 retell
      // that left only the search box covered): the keywords box and the nightly-walk time
      // box. A half-typed hour is an edit too — and a browser time box spends Escape on its
      // own picker — so Escape over either one abandons the edit and must NOT close the
      // drawer out from under it. The add box stays out of this list for its standing reason:
      // its replacement is a button whose press opens a NATIVE dialog this window cannot see,
      // and Escape in a button is no edit to abandon — and `.documents-schedule` wraps only
      // the clock's controls (boxes, checkboxes and their apply button), so guarding the
      // block guards no dialog that is not on this page.
      const inField =
        target instanceof HTMLElement &&
        target.closest(".documents-search, .documents-schedule") !== null;
      if (event.key === "Escape" && !inField) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  if (documents === null) {
    return (
      <aside className="documents" role="dialog" aria-label="Documents">
        <header>
          <h2>Documents</h2>
          <Tipped
            id={tipId("documents_close")}
            place="below-left"
            text={
              "Closes this panel. Nothing is changed or cancelled: this build has no walk that " +
              "closing could cancel, and the panel holds nothing that closing discards."
            }
          >
            <button type="button" onClick={onClose}>
              close
            </button>
          </Tipped>
        </header>
        <p className="documents-note">
          This build has no documents layer — no directory walking, no embedding, no collection. Your
          files are not read by anything on this machine.
        </p>
      </aside>
    );
  }

  // A `problem` on the frame is a note about the last command, not a lock: the way to answer a
  // refusal is usually another command (Stop, then Index). Only a closed socket stops the buttons.
  const canSend = online;
  const walking = documents.runningRoot !== "";
  // ADR-172: the path no longer travels through a field — it rides the pick frame, so the add
  // press is pressable only when a pick frame actually named a folder. The length ceiling is the
  // wire's own (ROOT_LIMIT above, E1 fix): past it the panel refuses, because the door would only
  // answer that press with a refusal sentence. The backend's directory checks stay the last word
  // for everything this rule cannot predict — a missing folder, an unopenable one — in a sentence,
  // before any row is written.
  const pick = documents.pick;
  const canAdd = canSend && pick !== null && pick.root !== "" && pick.root.length <= ROOT_LIMIT;

  function submitAdd() {
    // The whole guard again, not just the button rule: Enter still reaches the form submit from a
    // focused button even when the button is disabled.
    if (!canAdd || pick === null) return;
    onAddSource(pick.root);
    // The pick sentence is forgotten the moment its folder becomes a row (ADR-172): the roster is
    // painted by the `documents.state` frame answering the add, and a sentence about a folder that
    // is now a row, lingering beside it, would claim the press had not happened. This window
    // forgetting is the whole act — no command, the pick changed nothing on the server.
    onClearPick();
  }

  function submitSearch() {
    // The guard again for the Enter-in-the-box path, and the empty needle asks for nothing:
    // an empty query with an empty root would be a page of the whole corpus nobody asked for,
    // and "show me everything" is what the folder's own files button already means.
    const needle = search.trim();
    if (!canSend || needle === "") return;
    // Root "" with the needle: the search is folder-agnostic by the person's own wording, and
    // the backend answers one page across every root (ADR-167).
    onListFiles("", needle);
  }

  return (
    <aside className="documents" role="dialog" aria-label="Documents">
      <header>
        <h2>Documents</h2>
        <Tipped
          id={tipId("documents_close")}
          place="below-left"
          text={
            "Closes this panel. Nothing is changed or cancelled: a running walk keeps walking — it " +
            "belongs to the backend process, not this window — and a folder you picked but have " +
            "not added stays picked, waiting in this window."
          }
        >
          <button type="button" onClick={onClose}>
            close
          </button>
        </Tipped>
      </header>

      <p className="documents-state" data-state={documents.state}>
        {documents.state === "walking"
          ? `walking ${documents.runningRoot}${documents.stopping ? " — stopping" : ""}`
          : documents.state === "off"
            ? "retrieval is switched off in Settings; that switch needs a restart"
            : documents.state === "empty"
              ? "armed, no folder added yet"
              : `${documents.sources.length} folder${documents.sources.length === 1 ? "" : "s"}, nothing walking`}
      </p>

      {/*
        The walk-now press (ADR-166): the night clock's fire with a hand on it. It sits beside the
        walk's live line because that line is what the press works through — one folder at a time,
        each named as the sequence walks it. Greyed while anything walks (one at a time, and this
        press does not change that) and greyed with nothing declared: a press that could not do
        anything is the affordance this panel refuses to draw.
      */}
      <div className="documents-walkall">
        <Tipped
          id={tipId("documents_walk_all")}
          text={
            walking
              ? "Greyed while a walk runs: this build walks one folder at a time — it walks the " +
                "folders one after another, never at once. Stop the running one, or wait."
              : documents.sources.length === 0
                ? "Greyed until a folder is declared: this press walks the folders listed below, " +
                  "in that order, and there is nothing to walk."
                : "Walks every folder the panel lists, one after another in that order: the same " +
                  "walk each folder's index button makes — every readable file, at any depth, " +
                  "changed files read and embedded, unchanged ones skipped on their hash. It is " +
                  "the night walk's job, asked now instead of scheduled. It reads the files and " +
                  "changes none of them; it writes vectors in the collection. A pressed Stop " +
                  "stops the walking folder at a file boundary; the folders still after it are " +
                  "not walked at all. It takes minutes."
          }
        >
          <button
            type="button"
            disabled={!canSend || walking || documents.sources.length === 0}
            onClick={onWalkAll}
          >
            walk all now
          </button>
        </Tipped>
      </div>

      {/*
        The two posture facts that decide whether any button here can do anything, drawn as chips
        even when they are the default. A missing switch and a missing payload look identical from
        a source list, and the fixes are different: one is Settings and a restart, the other is a
        word about the packaged build.
      */}
      <div className="documents-rules">
        <Tipped
          id={tipId("documents_rule_enabled")}
          text={
            "Whether this process armed the retrieval layer at launch: an unarmed layer and an " +
            "empty corpus look identical from the row list, and only one answers an index press. " +
            "Switching it is a Settings change and needs a restart on purpose — a running process " +
            "cannot pick up the walk, the embedder's weights and the database client mid-flight."
          }
        >
          <span className="chip" data-effect={documents.enabled ? "read-only" : "destructive"}>
            {documents.enabled ? "layer armed at launch" : "switched off in config"}
          </span>
        </Tipped>
        <Tipped
          id={tipId("documents_rule_extra")}
          text={
            "Whether this build carries the embedding payload — the quantised ONNX weights and the " +
            "libraries that read them. Without it no file can be embedded and no walk can start, " +
            "whatever the switch above says. In a dev checkout the fix is 'uv sync --extra rag'; " +
            "the packaged build carries it already."
          }
        >
          <span className="chip" data-effect={documents.extraPresent ? "read-only" : "destructive"}>
            {documents.extraPresent ? "embedding payload present" : "no embedding payload — see the tip"}
          </span>
        </Tipped>
        <Tipped
          id={tipId("documents_rule_collection")}
          text={
            "The one collection this build writes to. Every root walks into the same collection by " +
            "design: one person, one corpus, and retrieval does not need to know which folder a " +
            "chunk came from to find it."
          }
        >
          <span className="chip">
            collection <code>{documents.collection}</code>
          </span>
        </Tipped>
        <Tipped
          id={tipId("documents_rule_points")}
          text={
            "How many vectors the collection itself reported — at the end of a walk or when the " +
            "panel first opened, never counted here. “Not counted yet” is deliberately not " +
            "“zero”: the process may hold a full corpus of rows and still not have asked the " +
            "database."
          }
        >
          <span className="chip">
            {documents.pointsCount === null
              ? "vectors not counted by this process yet"
              : `${documents.pointsCount} vector${documents.pointsCount === 1 ? "" : "s"} in the collection`}
          </span>
        </Tipped>
        <Tipped
          id={tipId("documents_rule_database")}
          text={
            "What the database connection check last answered, in the backend's own words. Empty " +
            "means nobody has asked since this process started; the first panel open asks once."
          }
        >
          <span className="chip" data-effect={documents.database === "" ? "unclassified" : "read-only"}>
            {documents.database === "" ? "database not asked about yet" : documents.database}
          </span>
        </Tipped>
      </div>

      {/* The refusal verbatim — the service's sentences name their own fix, so editing them here
          would hide it. `problem` is empty or absent until the backend refuses something. */}
      {documents.problem === null || documents.problem === "" ? null : (
        <p className="documents-problem">{documents.problem}</p>
      )}

      {documents.lastRun === null ? null : (
        <p className="documents-note">{lastRunLine(documents.lastRun)}</p>
      )}

      {documents.progress === null ? null : (
        <p
          className="documents-progress"
          data-status={documents.progress.status}
          data-root={documents.progress.root}
        >
          {progressLine(documents.progress)}
        </p>
      )}

      {/*
        The night clock (ADR-165), drawn between the walk's live line and the add box because
        these are its options: who decides when a folder gets walked. It sits under the posture
        facts on purpose — both of those switches (`[rag].enabled` here, `[documents].enabled`
        in the block below) have to be on before any hour here means anything, and a schedule
        control drawn above the facts that gate it would be offering an arrangement that cannot
        arrive.
      */}
      <section className="documents-section documents-night">
        <h3>Night walks</h3>
        <NightClockSwitch
          view={documents}
          row={enabledRow}
          online={canSend}
          restarting={restarting}
          onPatch={onPatch}
          onRestart={onRestart}
        />
        <NightClockSchedule view={documents} online={canSend} onPatch={onPatch} />
      </section>

      {/*
        The standing intent, not a run: adding a source writes a row and changes nothing else. The
        sentence over the control is the corpus law (ADR-161), because this is the control a person
        reaches for right before their files get read — and reading is the only thing that will ever
        happen to them. ADR-172 replaced the typed box with the person's own folder dialog: the page
        cannot know an absolute path (the Tauri capabilities grant this webview zero permissions and
        Chromium hands a folder pick over as relative names only), so the dialog lives in the
        sidecar and the chosen path rides the frame back. The pick itself writes NOTHING — the add
        press below stands it up, unchanged along `documents.add_source`. The old `label` + `input`
        are gone, not hidden beside the button: two ways to name a folder, one of them the
        copy-paste this ask called easier-not, is the posture the ask rejected.
      */}
      <form
        className="documents-add"
        onSubmit={(event) => {
          event.preventDefault();
          submitAdd();
        }}
      >
        <Tipped
          id={tipId("documents_browse")}
          text={
            "Opens this machine’s own folder dialog — the dialog itself opens, reads and writes " +
            "nothing: it hands back one path, and closing it without choosing is an answer, not " +
            "an error. The add press below keeps its rule word for word: Files are never created, " +
            "deleted, moved or rewritten by any of this — only text read out of the corpus is " +
            "written anywhere, and then into the vector database, never back beside the file. The " +
            "pick adds nothing; “add this folder” stands it up, and even that press walks nothing."
          }
        >
          <button type="button" data-browse onClick={onPickFolder} disabled={!canSend}>
            browse
          </button>
        </Tipped>
        {pick === null ? (
          // Three postures, each said out loud rather than left for the person to infer from a
          // greyed button: nothing picked yet, a path held and inert, a dialog closed.
          <p className="documents-picked" data-posture="empty">
            no folder picked yet — press browse to point at one; the pick itself adds nothing
          </p>
        ) : pick.root === "" ? (
          <p className="documents-picked" data-posture="cancelled">
            {pick.sentence}
          </p>
        ) : (
          <p className="documents-picked" data-posture="picked">
            <code>{pick.root}</code> — {pick.sentence}
          </p>
        )}
        <Tipped
          id={tipId("documents_add_submit")}
          text={
            "Writes the folder you picked into the store as a standing intent. It walks nothing by " +
            "itself — “index” on the new row is what reads files — so greyed means only that no " +
            "folder is picked yet or the socket is closed. A folder that is not there, or cannot " +
            "be opened, is refused before the row is written, with the reason above."
          }
        >
          <button type="submit" disabled={!canAdd}>
            add this folder
          </button>
        </Tipped>
        <Tipped
          id={tipId("documents_refresh")}
          text={
            "Asks the backend for the whole paint again: the row list, the counts, the database " +
            "line, and a fresh count of the collection. It changes nothing; it only asks."
          }
        >
          <button type="button" disabled={!online} onClick={onRefresh}>
            refresh
          </button>
        </Tipped>
      </form>

      <section className="documents-section">
        <h3>Folders</h3>
        {/*
          The folder-agnostic search (ADR-167), drawn over the folder list because the person
          asked for it in this view — and it deliberately does NOT belong to any folder row:
          the corpus is one collection, so a search has no folder to be scoped to. A client-
          side filter over the rows currently on screen would search a 500-row page and call
          it the corpus; this sends the needle to the store, which answers one page across
          every root and says so in its own echoed `query`.
        */}
        <form
          className="documents-search"
          onSubmit={(event) => {
            event.preventDefault();
            submitSearch();
          }}
        >
          <label>
            <span>search all indexed files</span>
            <Tipped
              id={tipId("documents_search_needle")}
              text={
                "Looks for this text in the stored path of EVERY indexed file, in every folder " +
                "at once — it is not scoped to a folder, because every folder walks into the " +
                "same one collection. The match is a substring of the path; a folder's name in " +
                "the needle finds everything under it. The answer is one page of at most 500 " +
                "rows and says so if there were more."
              }
            >
              {/* E2 (2026-11-12 audit): this label wraps the box for LAYOUT and its subtree also
                  holds the bubble, so without a name of its own the whole sentence would be the
                  box's accessible name. The `aria-label` repeats the visible label text and wins
                  the name computation; the pinned audit test refuses this shape panel-wide. */}
              <input
                type="text"
                value={search}
                aria-label="search all indexed files"
                maxLength={512}
                spellCheck={false}
                placeholder="part of a file name"
                disabled={!online}
                onChange={(event) => setSearch(event.target.value)}
              />
            </Tipped>
          </label>
          <Tipped
            id={tipId("documents_search_submit")}
            text={
              "Asks the store for the matching rows — every folder's, in one page, newest first. " +
              "Greyed while the box is empty: an empty needle would ask for the whole corpus, " +
              "and \"show me the rows\" is what a folder's own files button is for."
            }
          >
            <button type="submit" disabled={!canSend || search.trim() === ""}>
              search
            </button>
          </Tipped>
        </form>
        {documents.sources.length === 0 ? (
          <p className="documents-note">
            no folder has been added yet. Adding one writes an intent and reads nothing; “index” on
            the row is what opens files.
          </p>
        ) : (
          <ul className="source-list">
            {documents.sources.map((source) => (
              <SourceRow
                key={source.root}
                source={source}
                online={canSend}
                walking={walking}
                stopping={documents.stopping && documents.runningRoot === source.root}
                armed={armed === source.root}
                selected={documents.files?.root === source.root}
                onArm={() => setArmed(source.root)}
                onDisarm={() => setArmed(null)}
                onIndex={() => onIndex(source.root)}
                onStop={() => onStop(source.root)}
                onFiles={() => onListFiles(source.root)}
                onClearFiles={onClearFiles}
                onRemove={() => {
                  onRemoveSource(source.root);
                  setArmed(null);
                }}
              />
            ))}
          </ul>
        )}
      </section>

      {documents.files === null ? null : (
        <section className="documents-section documents-files-section">
          {/*
            The heading reads the FRAME, not the panel's mood: a page names itself by its
            `root`, and a search page by its echoed `query` (ADR-167) — "in every folder" is
            the frame's own root:"" posture, not an assumption made here.
          */}
          <h3>
            {documents.files.query ? (
              <>
                Files matching <code>{documents.files.query}</code>, in every folder
              </>
            ) : (
              <>
                Files in <code>{documents.files.root}</code>
              </>
            )}
          </h3>
          <div className="documents-counts">
            {Object.entries(documents.files.counts).map(([status, count]) => (
              <span key={status} className="chip" data-status={status}>
                {count} {status}
              </span>
            ))}
          </div>
          {documents.files.truncated ? (
            <p className="documents-note">
              {documents.files.query
                ? "this is the first 500 matching rows across every folder — the counts above are the whole corpus's, these rows are not."
                : "this is the first 500 rows — the counts above are the whole root's, these rows are not."}
            </p>
          ) : null}
          {documents.files.files.length === 0 ? (
            <p className="documents-note">
              {documents.files.query
                ? "no indexed file path contains that text — the search matches names and folders, not file contents."
                : "the store holds no rows for this folder yet — “index” writes one row per file it opens."}
            </p>
          ) : (
            <ul className="file-list">
              {documents.files.files.map((file) => (
                <FileRow
                  key={file.path}
                  file={file}
                  online={canSend}
                  walking={walking}
                  armed={armedFile === file.path}
                  onArm={() => setArmedFile(file.path)}
                  onDisarm={() => setArmedFile(null)}
                  onUpdate={() => onUpdateFile(file.path, documents.files?.query ?? "")}
                  onRemove={() => {
                    onRemoveFile(file.path, documents.files?.query ?? "");
                    setArmedFile(null);
                  }}
                />
              ))}
            </ul>
          )}
        </section>
      )}
    </aside>
  );
}

/** One boundary of a running walk, said from the frame alone. */
function progressLine(progress: NonNullable<DocumentsView["progress"]>): string {
  if (progress.status === "failed") {
    return progress.detail === "" ? "the walk failed" : progress.detail;
  }
  if (progress.status === "stopping") {
    return (
      "stop asked — waiting for the file being read to finish; " +
      "the worst case is 120 s, the extractor's wall"
    );
  }
  if (progress.status === "stopped") {
    return `stopped — ${progress.seen} seen so far`;
  }
  if (progress.status === "started") {
    return `walk started for ${progress.root}`;
  }
  if (progress.status === "finished") {
    return (
      `walk finished — ${progress.seen} seen, ${progress.indexed} indexed, ` +
      `${progress.unchanged} unchanged, ${progress.skipped} skipped, ${progress.chunks} chunks`
    );
  }
  return (
    `on ${progress.path} — ${progress.seen} seen, ${progress.indexed} indexed, ` +
    `${progress.unchanged} unchanged, ${progress.chunks} chunks`
  );
}

/**
 * One standing folder and its controls.
 *
 * Index is greyed while any walk runs — this build walks one root at a time by decision, and the
 * refusal sentence that would answer a press is the service's own, already pinned in tests. The
 * panel greys the button so the refusal is only ever met when it is the interesting one (two
 * windows, one backend).
 */
function SourceRow({
  source,
  online,
  walking,
  stopping,
  armed,
  selected,
  onArm,
  onDisarm,
  onIndex,
  onStop,
  onFiles,
  onClearFiles,
  onRemove,
}: {
  source: DocumentsSourceSummary;
  online: boolean;
  walking: boolean;
  stopping: boolean;
  armed: boolean;
  selected: boolean;
  onArm: () => void;
  onDisarm: () => void;
  onIndex: () => void;
  onStop: () => void;
  onFiles: () => void;
  /** The shown folder's second press hides its page — locally, no command (ADR-168): the
   *  backend never learns a window is holding one, so there is nothing on it to un-ask. */
  onClearFiles: () => void;
  onRemove: () => void;
}) {
  return (
    <li className="source-row">
      <div className="source-head">
        <b>
          <code>{source.root}</code>
        </b>
        <span className="source-when">
          {source.added_at} <i>UTC</i>
        </span>
      </div>
      <div className="source-meta">
        <span className="chip">{countLine(source)}</span>
      </div>
      <div className="source-row-actions">
        <Tipped
          id={tipId(`source_${source.root}_index`)}
          text={
            walking
              ? "Greyed while a walk runs: this build walks one folder at a time — a walk is " +
                "minutes to tens of minutes, and two at once would double the same embedding work " +
                "on one CPU. Stop the running one, or wait for it."
              : "Walks this folder and every folder inside it, at any depth — one declared folder " +
                "is enough for a whole tree. Every file whose content changed since the last walk " +
                "is opened, read, split and embedded, and its vectors replace what the collection " +
                "held for it. Unchanged files are skipped on their hash, and files that " +
                "disappeared since the last walk retire their vectors. It takes minutes, and it " +
                "is what opens files for the first time."
          }
        >
          <button type="button" disabled={!online || walking} onClick={onIndex}>
            index
          </button>
        </Tipped>
        {stopping ? (
          <span className="chip" data-effect="unclassified">
            stopping — waiting for the current file
          </span>
        ) : walking ? (
          <Tipped
            id={tipId(`source_${source.root}_stop`)}
            text={
              "Asks a running walk to stop at the next file boundary. A file already being parsed " +
              "is paid for — worst case the extractor's 120-second wall, measured on a real 27 MB " +
              "PDF — and files already written keep their vectors; the walk simply does not " +
              "continue. Stopping is an outcome, not a failure."
            }
          >
            <button type="button" disabled={!online} onClick={onStop}>
              stop
            </button>
          </Tipped>
        ) : null}
        <Tipped
          id={tipId(`source_${source.root}_files`)}
          text={
            "Asks for this folder's file rows — one per file the store has a verdict on, with the " +
            "backend's own sentence for every refusal, and the first 500 of them at most. The " +
            "answer replaces this window's file list; closing forgets it." +
            (selected
              ? " Clicking it again hides this list — it asks nothing of the backend."
              : "")
          }
        >
          <button
            type="button"
            disabled={!online}
            onClick={() => (selected ? onClearFiles() : onFiles())}
          >
            {selected ? "files (shown)" : "files"}
          </button>
        </Tipped>
        {/*
          Two clicks, and the armed click says exactly what it takes with it — and, in this panel
          more than any other, what it does NOT take. This person's own words set the rule: the
          throwaway is the collection, never the files.
        */}
        <Tipped
          id={tipId(`source_${source.root}_remove`)}
          text={
            armed
              ? "Removes this folder's rows from the store and asks the database to delete its " +
                "vectors. Nothing under the folder is touched: no file is deleted, moved, renamed " +
                "or rewritten. Clicking away cancels. There is no undo, but the files are all " +
                "still there, so “index” can rebuild the collection from them."
              : "Asks first, because this one deletes: the store's rows for this folder and the " +
                "vectors that belong to them. The files themselves are never in reach of this " +
                "button — reading is all this build ever does to a corpus."
          }
        >
          <button
            type="button"
            className="danger"
            data-armed={armed ? "true" : "false"}
            disabled={!online}
            onClick={() => (armed ? onRemove() : onArm())}
            onBlur={onDisarm}
          >
            {armed ? "remove rows and vectors, files stay" : "remove"}
          </button>
        </Tipped>
      </div>
    </li>
  );
}

/**
 * One file's verdict, in the store's words — and, since ADR-167, the two verbs worded from
 * that verdict: **update** this one file without re-walking its folder, and **remove** this
 * one row and its vectors without touching its folder's other files.
 *
 * The `error` sentence is still the point of the row: it is why a `failed` or `skipped` file
 * exists at all — "image-only pages (a scan) get no text from this build, which does not OCR",
 * an owner file, a wall timeout — and it is the backend's text, printed unchanged. Note that a
 * `failed` row is exactly what **update** is for: the incremental rule refuses to treat a
 * digest match on a failed verdict as up to date, so this press re-opens the file.
 *
 * Both buttons grey while any walk runs — the single-flight refusal is the backend's to give,
 * and the panel greys so the refusals it does show are the interesting ones (two windows, one
 * backend). The remove arms twice like the folder's, and the armed label carries the corpus
 * law for one file: the row and its vectors go, the file on the disk stays.
 */
function FileRow({
  file,
  online,
  walking,
  armed,
  onArm,
  onDisarm,
  onUpdate,
  onRemove,
}: {
  file: DocumentsFileRow;
  online: boolean;
  walking: boolean;
  armed: boolean;
  onArm: () => void;
  onDisarm: () => void;
  onUpdate: () => void;
  onRemove: () => void;
}) {
  return (
    <li className="file-row" data-status={file.status}>
      <div className="file-head">
        <b>
          <code>{file.path}</code>
        </b>
        <span className="chip" data-status={file.status}>
          {file.status}
        </span>
      </div>
      <div className="file-meta">
        <span className="chip">{file.size} bytes</span>
        {file.status === "indexed" ? <span className="chip">{file.chunks} chunks</span> : null}
        <span className="chip">
          {file.indexed_at} <i>UTC</i>
        </span>
      </div>
      {file.error === "" ? null : <p className="file-error">{file.error}</p>}
      <div className="file-row-actions">
        <Tipped
          id={tipId(`file_${file.path}_update`)}
          text={
            walking
              ? "Greyed while a walk runs: one at a time is the rule for a folder walk and for " +
                "this one file alike, and the running walk may well be re-reading this very file."
              : "Re-reads just this file: its hash is taken first, and if its content did not " +
                "change since the last walk it costs one hash and nothing else — the same " +
                "incremental rule the folder walks run on. Old vectors are deleted before the new " +
                "ones are written, so the file is never findable twice. Press it after editing the " +
                "document, and after any fix to a file that shows failed. It reads the file and " +
                "changes none of it."
          }
        >
          <button type="button" disabled={!online || walking} onClick={onUpdate}>
            update
          </button>
        </Tipped>
        {/*
          Two clicks like the folder's remove, and the armed label says what goes and what
          stays — for one file the law is just as load-bearing as for a folder: the throwaway
          is the collection, never the files.
        */}
        <Tipped
          id={tipId(`file_${file.path}_remove`)}
          text={
            armed
              ? "Forgets this file's row and asks the database to delete the vectors that came " +
                "from it. The file itself stays exactly where it is — this button reaches the " +
                "store and the collection only. Clicking away cancels. There is no undo, but the " +
                "file is still there, so “update” or “index” can put it back."
              : "Asks first, because this one deletes: the store's row for this file and the " +
                "vectors of its chunks. Not the file — reading is all this build ever does to " +
                "a corpus."
          }
        >
          <button
            type="button"
            className="danger"
            data-armed={armed ? "true" : "false"}
            disabled={!online || walking}
            onClick={() => (armed ? onRemove() : onArm())}
            onBlur={onDisarm}
          >
            {armed ? "remove row and vectors, file stays" : "remove"}
          </button>
        </Tipped>
      </div>
    </li>
  );
}

/**
 * The hour ticking with the automatic box is armed, if the box is ticked with an empty field.
 * It is this build's shipped `[documents].schedule` (`config.py::DocumentsConfig`) spelled a
 * second time on purpose: a panel that armed some other default would be a second source of
 * truth about what "at night" means, and the shipped 02:00 is a backend decision, not a UI one.
 */
const NIGHT_CLOCK = "02:00";

/**
 * `[documents].enabled` — the restart-required master switch for the night clock (ADR-165).
 *
 * The `AutoCommitSwitch` discipline, kept whole, because the case is the same one:
 *
 * * The running value comes from the surface (`schedule_enabled`, stamped by the clock); the
 *   *staged* value comes only from the settings row. The patch stages rather than lands, because
 *   the clock is armed at launch — `maximus/rag/scheduler.py` starts its loop task there and a
 *   running process neither grows one nor throws one away under itself.
 * * While something is staged, the button's job is the undo: patching back the running value is
 *   what clears the stage.
 * * What the switch turns on is stated every time, with its gates: the walk it starts is this
 *   panel's own index press on every declared folder, one at a time, reading only — but it also
 *   needs the retrieval layer armed and a folder declared, and the panel says so rather than
 *   letting the hour alone look like a promise.
 */
function NightClockSwitch({
  view,
  row,
  online,
  restarting,
  onPatch,
  onRestart,
}: {
  view: DocumentsView;
  row: SettingDescription | null;
  online: boolean;
  restarting: boolean;
  onPatch: (patch: Record<string, unknown>) => void;
  onRestart: () => void;
}) {
  const running = view.scheduleEnabled;
  const staged = row?.has_pending === true && row.pending === true;
  const waiting = row?.has_pending === true;
  const patchable = row === null || row.patchable !== false;
  const target = waiting ? running : !running;

  if (!patchable) {
    // A refused path is not a control. The value is still painted by the sentence below — this
    // process does or does not hold a night clock — and the row's reason says where it is set.
    return (
      <div className="documents-night-switch" data-on={running} data-pending={false}>
        <p className="documents-note">
          {row?.restart_reason ?? "this is set in config.toml, not here"} — the settings panel has no
          control for it either.
        </p>
      </div>
    );
  }

  return (
    <div className="documents-night-switch" data-on={running} data-pending={waiting}>
      <div className="documents-night-switch-row">
        <Tipped
          id={tipId("documents_night_switch")}
          text={
            waiting
              ? "Clears the change that is saved but not yet in force, back to the value this " +
                "process started with. The clock is armed at launch, so a patch cannot arm or " +
                "disarm it under a running process — without this button a saved change could " +
                "only be undone by editing a file."
              : running
                ? "Takes the night clock away from the next launch. The hour set below stays set " +
                  "and simply stops arriving, and every folder walks only when you press index. " +
                  "A running walk is not cancelled — the switch lands at the next launch."
                : "Gives the next launch a night clock: at the hour set below it walks every " +
                  "folder you declared, one at a time, through the same service this panel's " +
                  "index button drives — the same one-walk rule, the same refusals, and the same " +
                  "reading-only law. It needs that hour, a folder declared above, and the " +
                  "retrieval layer armed to do anything at all."
          }
        >
          <button
            type="button"
            disabled={!online}
            onClick={() => onPatch({ documents: { enabled: target } })}
          >
            {waiting
              ? "put the night clock back as it runs"
              : running
                ? "stop the nightly walks"
                : "let it walk my folders at night"}
          </button>
        </Tipped>
        {waiting ? (
          <Tipped
            id={tipId("documents_night_restart")}
            place="below-left"
            text={
              "Restarts the assistant process so the saved switch takes effect now instead of at " +
              "the next launch. Offered only while something is staged. A restart stops any walk " +
              "that is running where it stands — a walk does not survive a backend restart — and " +
              "takes a few seconds; nothing of yours is deleted, and files already embedded keep " +
              "their vectors."
            }
          >
            <button
              type="button"
              className="documents-night-restart"
              disabled={!online || restarting}
              onClick={onRestart}
            >
              {restarting ? "restarting…" : "restart now"}
            </button>
          </Tipped>
        ) : null}
      </div>

      {row?.warning ? <p className="documents-problem">{row.warning}</p> : null}

      <p className="documents-note">
        {waiting
          ? `Saved, and the next launch will ${staged ? "start these walks on its own at night" : "walk only when you press index"}. This process still ${running ? "holds a night clock" : "has no night clock"}. `
          : running
            ? "This process holds a night clock: at the hour below it walks every declared folder, one at a time. "
            : "Nothing reads your folders unless you press index here. "}
        The switch is armed at launch and needs a restart on purpose — whether this process may open
        your files while you sleep is a decision it should not take under itself mid-run.
      </p>
    </div>
  );
}

/**
 * When the night walk starts, and what happens to a night this machine was not awake for
 * (ADR-165) — the `DreamSchedule` shape pointed at the documents clock.
 *
 * Same discipline, same reason: nothing is applied optimistically. The patch goes out, the clock
 * re-arms and the service republishes `documents.state`, and that frame is what moves the box —
 * so a change made from the settings panel or `config.toml` arrives here as the same paint. The
 * three live fields (`schedule`, `idle_only`, `catch_up`) land on the running clock without a
 * restart; only `enabled` above stages, and this component never patches it.
 *
 * The hour and the switch above are different settings with different consequences, so the note
 * below states each in its own sentence: a clock that is switched off with an hour set has an
 * hour that will never arrive, and "next walk 02:00" about it would describe a walk that is not
 * going to happen. And the next-run time is only ever the clock's own `next_run_at` — this page
 * has no clock and does not invent one.
 */
function NightClockSchedule({
  view,
  online,
  onPatch,
}: {
  view: DocumentsView;
  online: boolean;
  onPatch: (patch: Record<string, unknown>) => void;
}) {
  const schedule = view.schedule;
  const [time, setTime] = useState(schedule);
  /*
   * The box follows the schedule the backend reports, unless this panel has sent a time the
   * backend has not answered yet — the `DreamSchedule` guard, kept line for line, including the
   * rule its callers keep: the ref is armed with a value the box is being shown at the same
   * moment, or a frame answering a value the box never showed gets treated as already applied
   * and the box keeps whatever it happened to hold.
   */
  const sent = useRef(schedule);
  useEffect(() => {
    if (sent.current === schedule) return;
    sent.current = schedule;
    setTime(schedule);
  }, [schedule]);

  const automatic = schedule !== "";
  const pending = time !== schedule;

  /**
   * Sends a schedule and marks it as sent, and deliberately does not touch the hour box —
   * ticking arms a default hour that has to appear in the box as well as on the wire, and
   * unticking leaves a typed hour where it is. (The `DreamSchedule` split, same reasons.)
   */
  function setSchedule(next: string) {
    sent.current = next;
    onPatch({ documents: { schedule: next } });
  }

  return (
    <div className="documents-schedule">
      <div className="documents-schedule-row">
        <label className="documents-schedule-toggle">
          <Tipped
            id={tipId("documents_schedule_auto")}
            text={
              "Whether the night clock has an hour at all. Unticked, the time beside this box stays " +
              "set and simply never arrives, and the collection changes only when you press index " +
              "— a pause without retyping your hour. This is not the master switch: the one above " +
              "decides whether the clock exists at all, and it needs a restart."
            }
          >
            <input
              type="checkbox"
              aria-label="walk automatically at night"
              checked={automatic}
              disabled={!online}
              onChange={(event) => {
                if (!event.target.checked) {
                  // Unticking sends an empty schedule and leaves the box where it is — an hour the
                  // person typed is paused, not taken back.
                  setSchedule("");
                  return;
                }
                // Ticking with an empty box arms this build's shipped default, and the box has to
                // show it in the same breath as the ref: the guard above only copies a *reported*
                // schedule into the box when it differs from what was sent.
                const next = time || NIGHT_CLOCK;
                setTime(next);
                setSchedule(next);
              }}
            />
          </Tipped>
          <span>walk automatically at night</span>
        </label>
        <Tipped
          id={tipId("documents_schedule_time")}
          text={
            "When the nightly walk starts, on the app's clock — the zone named under clock in " +
            "Settings, not necessarily this machine's. Typing a time arms nothing on its own — " +
            "the button beside it sends it — so a half-typed hour can never start a walk. The " +
            "value shown here is the one the running process reported, not the one last typed."
          }
        >
          <input
            type="time"
            value={time}
            step={300}
            aria-label="what time to walk the folders"
            disabled={!online || !automatic}
            onChange={(event) => setTime(event.target.value)}
          />
        </Tipped>
        {/*
          A separate apply rather than on-change: a time typed a digit at a time would otherwise
          re-arm the clock on every keystroke, and the clock is the thing that decides when an
          unattended walk through the whole corpus starts.
        */}
        <Tipped
          id={tipId("documents_schedule_apply")}
          place="below-left"
          text={
            "Sends the typed time and waits for the process to report what it adopted. Greyed " +
            "until the box differs from the reported value, so this panel cannot claim a time the " +
            "process never agreed to. The line underneath states the next walk from the clock's " +
            "own plan, not from the box."
          }
        >
          <button
            type="button"
            disabled={!online || !automatic || !pending || time === ""}
            onClick={() => setSchedule(time)}
          >
            set time
          </button>
        </Tipped>
      </div>

      <label className="documents-schedule-option">
        <Tipped
          id={tipId("documents_schedule_idle")}
          text={
            "Whether a walk that comes due while the assistant is busy waits instead of starting — " +
            "a walk is minutes to tens of minutes of embedding, and this gate keeps one out of a " +
            "live conversation. Waiting is not losing the hour: a held fire tries again every two " +
            "minutes until the machine is idle. The deferral is never written to the run ledger."
          }
        >
          <input
            type="checkbox"
            aria-label="only when nothing else is running"
            checked={view.idleOnly}
            disabled={!online}
            onChange={(event) => onPatch({ documents: { idle_only: event.target.checked } })}
          />
        </Tipped>
        <span>only when nothing else is running</span>
      </label>

      <label className="documents-schedule-option">
        <Tipped
          id={tipId("documents_schedule_catchup")}
          text={
            "What happens to an hour this machine was asleep or switched off for. Ticked, the " +
            "next launch makes that walk up once, through the same idle-only gate, so it waits " +
            "for quiet rather than starting on window open. A fire the run ledger already holds " +
            "for that hour is not owed a second time. Left alone, a missed night stays missed. " +
            "Read at startup, so this changes the next launch, not tonight."
          }
        >
          <input
            type="checkbox"
            aria-label="make up a missed night at startup"
            checked={view.catchUp}
            disabled={!online}
            onChange={(event) => onPatch({ documents: { catch_up: event.target.checked } })}
          />
        </Tipped>
        <span>make up a missed night at startup</span>
      </label>

      {/*
        One sentence per fact, the `DreamSchedule` rule: the hour, the switch above it, the
        retrieval layer, and the catch-up box are four settings with different fixes, and a note
        that merged them would tell someone their night is covered when one of the four is off.
        The next-walk time appears only when the running clock itself put one up.
      */}
      <p className="documents-note">
        {automatic
          ? `At ${schedule}${view.nextRunAt ? `, next walk ${view.nextRunAt}` : ""}. `
          : "No automatic walk — folders are indexed when you press index. "}
        {!view.scheduleEnabled
          ? "The night clock is switched off, so that hour will not arrive; the switch is above and needs a restart. "
          : ""}
        {view.state === "off"
          ? "Retrieval is switched off in Settings too, so even an armed clock would be refused at the hour. "
          : ""}
        {automatic && view.scheduleEnabled && view.state !== "off" && view.nextRunAt === null
          ? "No walk is planned yet — the clock re-plans itself when it next looks. "
          : ""}
        {view.catchUp
          ? "If this machine was off or asleep at that hour, the next launch makes that walk up once, through the same idle-only gate."
          : "A night this machine missed stays missed. This one takes effect at the next launch — by the time you can change it, tonight has already been decided."}
        {view.lastRunAt ? ` Last night walk the clock ran started ${view.lastRunAt}.` : ""}
      </p>
    </div>
  );
}
