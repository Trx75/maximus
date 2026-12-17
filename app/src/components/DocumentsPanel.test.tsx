import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { DocumentsPanel } from "./DocumentsPanel";
import {
  deriveDocuments,
  initialState,
  type MaximusState,
} from "../state/reducer";
import type {
  DocumentsFiles,
  DocumentsFileRow,
  DocumentsPicked,
  DocumentsProgress,
  DocumentsRunSummary,
  DocumentsSourceSummary,
  DocumentsSurface,
  SettingDescription,
} from "../lib/protocol";
import { duplicateTooltipIds, labelStainedControls, untippedControls } from "../lib/tipAudit";
// The same file the window runs, read as text — the `?raw` precedent this project already
// uses at App.test.tsx and markdown.test.tsx, for a claim about the FILE rather than about
// one render of it. The Escape guard is an effect on the live window; a static render runs
// no effects and this project has no jsdom, so the file itself is what a test can reach.
import panelSource from "./DocumentsPanel.tsx?raw";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `JobsPanel.test.tsx` and `DreamPanel.test.tsx`. What is under test is which sentence the panel
 * emits for which frame, which control it refuses to enable, and which words it refuses to change.
 * The commands the buttons send are pinned at the wire end (`test_server_ws.py`); a static render
 * cannot click, so the armed half of the remove button is checked through its bubble, which is the
 * half that carries the promise.
 */
function render(state: MaximusState, online = true): string {
  return renderToStaticMarkup(
    <DocumentsPanel
      documents={deriveDocuments(state)}
      online={online}
      onAddSource={vi.fn()}
      onRemoveSource={vi.fn()}
      onIndex={vi.fn()}
      onWalkAll={vi.fn()}
      onStop={vi.fn()}
      onListFiles={vi.fn()}
      onClearFiles={vi.fn()}
      onPickFolder={vi.fn()}
      onClearPick={vi.fn()}
      onUpdateFile={vi.fn()}
      onRemoveFile={vi.fn()}
      onRefresh={vi.fn()}
      onPatch={vi.fn()}
      enabledRow={null}
      restarting={false}
      onRestart={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

/** Render with a settings row handed to the panel, for the staged night-switch cases. */
function renderWithRow(
  state: MaximusState,
  enabledRow: SettingDescription | null,
): string {
  return renderToStaticMarkup(
    <DocumentsPanel
      documents={deriveDocuments(state)}
      online
      onAddSource={vi.fn()}
      onRemoveSource={vi.fn()}
      onIndex={vi.fn()}
      onWalkAll={vi.fn()}
      onStop={vi.fn()}
      onListFiles={vi.fn()}
      onClearFiles={vi.fn()}
      onPickFolder={vi.fn()}
      onClearPick={vi.fn()}
      onUpdateFile={vi.fn()}
      onRemoveFile={vi.fn()}
      onRefresh={vi.fn()}
      onPatch={vi.fn()}
      enabledRow={enabledRow}
      restarting={false}
      onRestart={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

function source(over: Partial<DocumentsSourceSummary> = {}): DocumentsSourceSummary {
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

function surface(over: Partial<DocumentsSurface> = {}): DocumentsSurface {
  return {
    sources: [source()],
    running_root: "",
    stopping: false,
    enabled: true,
    extra_present: true,
    collection: "maximus_documents",
    database: "",
    // The night clock's defaults, exactly as the backend's unstamped `DocumentsSurface` sends
    // them (ADR-165): hour set is not the default, armed is not the default.
    schedule: "",
    schedule_enabled: false,
    idle_only: true,
    catch_up: true,
    ...over,
  };
}

function lastRun(over: Partial<DocumentsRunSummary> = {}): DocumentsRunSummary {
  return {
    root: "D:/Documents",
    seen: 20,
    unchanged: 3,
    indexed: 14,
    chunks: 96,
    skipped: 1,
    retired: 2,
    failures: 2,
    stopped: false,
    fatal: "",
    finished_at: "2026-11-08T18:12:04.000Z",
    ...over,
  };
}

function fileRow(over: Partial<DocumentsFileRow> = {}): DocumentsFileRow {
  return {
    path: "D:/Documents/notes.txt",
    status: "indexed",
    chunks: 3,
    error: "",
    size: 4210,
    indexed_at: "2026-11-08T18:11:50.000Z",
    ...over,
  };
}

function filesPage(over: Partial<DocumentsFiles> = {}): DocumentsFiles {
  return {
    root: "D:/Documents",
    files: [fileRow()],
    truncated: false,
    counts: { indexed: 14, failed: 2, skipped: 1 },
    ...over,
  };
}

function progress(over: Partial<DocumentsProgress> = {}): DocumentsProgress {
  return {
    root: "D:/Documents",
    status: "file",
    path: "D:/Documents/report.pdf",
    seen: 7,
    indexed: 5,
    unchanged: 1,
    skipped: 1,
    chunks: 31,
    failures: 0,
    detail: "",
    ...over,
  };
}

function stateWith(
  documents: DocumentsSurface | null,
  files: DocumentsFiles | null = null,
  prog: DocumentsProgress | null = null,
  pick: DocumentsPicked | null = null,
): MaximusState {
  return {
    ...initialState,
    documents,
    documentsFiles: files,
    documentsProgress: prog,
    documentsPick: pick,
  };
}

describe("the panel a build without the layer gets", () => {
  it("says the layer is absent, and draws no controls that could act on files", () => {
    const html = render(stateWith(null));
    expect(html).toContain("This build has no documents layer");
    expect(html).toContain("Your files are not read by anything on this machine");
    // No add box, no browse button, no source rows, no Index, no night clock — the whole command
    // surface is absent, not greyed, options included (ADR-165). A build without the documents
    // layer must not draw a browse button that would open a dialog for a corpus that cannot exist:
    // the socket refuses the press anyway (pinned in `test_server_ws.py`), and the drawer refuses
    // to draw the press at all (ADR-172).
    expect(html).not.toContain("add this folder");
    expect(html).not.toContain(">browse<");
    expect(html).not.toContain(">index<");
    expect(html).not.toContain("Night walks");
    expect(html).toContain(">close<");
  });
});

describe("what the one state line admits", () => {
  it("off is the settings switch, and says the restart with it", () => {
    const html = render(stateWith(surface({ enabled: false, sources: [] })));
    expect(html).toContain("retrieval is switched off in Settings; that switch needs a restart");
    expect(html).toContain("switched off in config");
  });

  it("empty is armed with nothing pointed at yet", () => {
    const html = render(stateWith(surface({ sources: [] })));
    expect(html).toContain("armed, no folder added yet");
    expect(html).toContain("no folder has been added yet");
  });

  it("idle counts the folders, and walking names the root it is walking", () => {
    const idle = render(stateWith(surface({ sources: [source(), source({ root: "D:/Other" })] })));
    expect(idle).toContain("2 folders, nothing walking");
    const walking = render(stateWith(surface({ running_root: "D:/Documents" })));
    expect(walking).toContain("walking D:/Documents");
    expect(walking).not.toContain("nothing walking");
  });

  it("stopping is drawn while the walk has not reached the boundary", () => {
    const html = render(
      stateWith(surface({ running_root: "D:/Documents", stopping: true })),
    );
    expect(html).toContain("walking D:/Documents — stopping");
    expect(html).toContain("stopping — waiting for the current file");
  });
});

describe("the walk-all press (ADR-166)", () => {
  it("sits under the live line, enabled when folders are declared and nothing walks", () => {
    const html = render(stateWith(surface({ sources: [source(), source({ root: "D:/Other" })] })));
    expect(html).toContain('class="documents-walkall"');
    const press = html.match(/<button[^>]*>walk all now<\/button>/);
    expect(press, "the press is not drawn at all").not.toBeNull();
    expect(press![0]).not.toContain("disabled");
  });

  it("greys while any walk holds the one slot, and says why in its own words", () => {
    const html = render(stateWith(surface({ running_root: "D:/Documents" })));
    expect(html).toMatch(/<button[^>]*disabled[^>]*>walk all now<\/button>/);
    expect(html).toContain("it walks the folders one after another, never at once");
  });

  it("greys with nothing declared rather than faking an affordance", () => {
    const html = render(stateWith(surface({ sources: [] })));
    expect(html).toMatch(/<button[^>]*disabled[^>]*>walk all now<\/button>/);
    expect(html).toContain("there is nothing to walk");
  });

  it("its bubble states the walk, the corpus law, and what a Stop ends", () => {
    const html = render(stateWith(surface()));
    // Static markup escapes apostrophes (`folder&#x27;s`), so every span asserted here is one
    // that survives the escaping whole.
    expect(html).toContain("Walks every folder the panel lists, one after another in that order");
    expect(html).toContain("It reads the files and changes none of them");
    expect(html).toContain("asked now instead of scheduled");
    expect(html).toContain("the folders still after it are not walked at all");
  });

  it("a build without the layer draws the press nowhere", () => {
    const html = render(stateWith(null));
    expect(html).not.toContain("walk all now");
  });
});

describe("the posture chips", () => {
  it("the missing embedding payload gets its own sentence and its own fix", () => {
    const html = render(stateWith(surface({ extra_present: false })));
    expect(html).toContain("no embedding payload — see the tip");
    expect(html).toContain("uv sync --extra rag");
    // The enabled chip stays green: the two failures are different and fixed differently.
    expect(html).toContain("layer armed at launch");
  });

  it("a count nobody took is not painted as zero", () => {
    const unasked = render(stateWith(surface()));
    expect(unasked).toContain("vectors not counted by this process yet");
    expect(unasked).not.toContain("0 vectors");
    const counted = render(stateWith(surface({ points_count: 0 })));
    expect(counted).toContain("0 vectors in the collection");
    const one = render(stateWith(surface({ points_count: 1 })));
    expect(one).toContain("1 vector in the collection");
  });

  it("the database line is the backend's words, and not asking is its own state", () => {
    const unasked = render(stateWith(surface()));
    expect(unasked).toContain("database not asked about yet");
    const down = render(
      stateWith(
        surface({ database: "nothing is listening on 127.0.0.1:6333 — is the container running?" }),
      ),
    );
    expect(down).toContain("nothing is listening on 127.0.0.1:6333 — is the container running?");
  });

  it("names the collection it writes to", () => {
    expect(render(stateWith(surface()))).toContain("maximus_documents");
  });
});

describe("refusals and outcomes, in the backend's words", () => {
  it("prints a refusal verbatim, with the fix its sentence names", () => {
    const html = render(
      stateWith(
        surface({
          problem:
            "a walk for 'D:/Documents' is already running — this build walks one root at a time; press Stop, or wait for it to finish",
        }),
      ),
    );
    expect(html).toContain("press Stop, or wait for it to finish");
    expect(html).toContain("class=\"documents-problem\"");
  });

  it("a stopped last run is an outcome, not a failure", () => {
    const html = render(stateWith(surface({ last_run: lastRun({ stopped: true }) })));
    expect(html).toContain("stopped at a file boundary");
    expect(html).toContain("20 seen, 14 indexed");
  });

  it("a fatal last run says it never started, and quotes why", () => {
    const html = render(
      stateWith(
        surface({ last_run: lastRun({ seen: 0, indexed: 0, fatal: "no collection named maximus_documents" }) }),
      ),
    );
    expect(html).toContain("last walk did not start: no collection named maximus_documents");
  });
});

describe("the walk's live line", () => {
  it("names the file the walk is on while it runs", () => {
    const html = render(stateWith(surface({ running_root: "D:/Documents" }), null, progress()));
    expect(html).toContain("on D:/Documents/report.pdf");
    expect(html).toContain("31 chunks");
  });

  it("the stopping line says the honest worst case", () => {
    const html = render(
      stateWith(
        surface({ running_root: "D:/Documents", stopping: true }),
        null,
        progress({ status: "stopping", path: "" }),
      ),
    );
    expect(html).toContain("stop asked — waiting for the file being read to finish;");
    // (The apostrophe in the rest of that sentence reaches the page as `&#x27;`, so the check
    // stops before it rather than pinning an escaping quirk.)
    expect(html).toContain("the worst case is 120 s");
  });

  it("a failed walk's line is the backend's detail sentence", () => {
    const html = render(
      stateWith(
        surface(),
        null,
        progress({ status: "failed", path: "", detail: "retrieval is switched off (rag.enabled)" }),
      ),
    );
    expect(html).toContain("retrieval is switched off (rag.enabled)");
  });
});

describe("the browse button and the pending pick (ADR-172)", () => {
  it("draws browse where the typed box was — and the typed box is gone", () => {
    // The person's ask was the box replaced, not joined. A leftover input beside the dialog would
    // be two ways to name a folder, one of them the copy-paste the ask called easier-not.
    const html = render(stateWith(surface()));
    expect(html).toContain('class="documents-add"');
    expect(html).toContain("add this folder");
    expect(html).toContain(">browse<");
    expect(html).not.toContain('placeholder="D:\\Documents"');
    expect(html).not.toContain("folder to read");
    // Online, browse is pressable — the dialog is the OS's, the press needs only the socket…
    expect(html).toMatch(/<button type="button"[^>]*data-browse[^>]*>browse<\/button>/);
  });

  it("offline greys browse like everything else, and add stays refused without a pick", () => {
    const html = render(stateWith(surface()), false);
    expect(html).toMatch(/<button type="button"[^>]*data-browse[^>]*disabled[^>]*>browse<\/button>/);
    // The add press has nothing to write until a pick frame arrives — an empty root is the old
    // box's empty-typed-path posture, now drawn as its own line instead of a half-typed box.
    expect(html).toMatch(/<button type="submit"[^>]*disabled[^>]*>add this folder<\/button>/);
    expect(html).toContain('data-posture="empty"');
  });

  it("the bubble over browse states both laws: the dialog is the OS's, and the pick adds nothing", () => {
    // The corpus law sentence the old box's bubble carried moves here — this is now the control a
    // person reaches for right before their files get read — and it travels with the new sentence
    // the ADR had to add: a picked path writes nothing until `add this folder` stands it up.
    const html = render(stateWith(surface()));
    expect(html).toContain("Files are never " + "created, deleted, moved or rewritten");
    expect(html).toContain("never back beside the file");
    expect(html).toContain("adds nothing");
  });

  it("a pick frame paints the path and the backend's sentence, and only then is add pressable", () => {
    const html = render(
      stateWith(surface(), null, null, {
        root: "D:/test/Perrin",
        sentence: "picked D:/test/Perrin — the dialog adds nothing; press add this folder",
      }),
    );
    expect(html).toContain("<code>D:/test/Perrin</code>");
    expect(html).toContain("the dialog adds nothing");
    expect(html).toContain('data-posture="picked"');
    // The press that stands it up: enabled, and enabled ONLY with a non-empty pick — the path
    // never travels through a text field again, it rides the frame.
    expect(html).toMatch(/<button type="submit"(?![^>]*disabled)[^>]*>add this folder<\/button>/);
  });

  it("a cancelled pick paints its sentence, names its posture, and leaves add refused", () => {
    // Closing the dialog is an answer, and it paints as one: a sentence in a posture of its own,
    // no path to add, no refusal styling — the backend sent a pick frame, not a refusal, and the
    // panel must not invent a failure the wire never said.
    const html = render(
      stateWith(surface(), null, null, {
        root: "",
        sentence: "you closed the folder dialog without choosing — nothing was added, nothing was read",
      }),
    );
    expect(html).toContain("without choosing");
    expect(html).toContain('data-posture="cancelled"');
    // The PICKED posture is what must be absent — no path is held. (The roster rows render their
    // own paths in `<code>`, so the tag alone says nothing; the posture attribute is the fact.)
    expect(html).not.toContain('data-posture="picked"');
    expect(html).toMatch(/<button type="submit"[^>]*disabled[^>]*>add this folder<\/button>/);
  });

  it("refuses add at the WIRE's length ceiling, not the OS's", () => {
    // (E1, 2026-11-12 audit) The panel's ceiling mirrored the OS path limit (32 767) while the
    // door refuses `root` at 4096 (`events.py`, `Field(max_length=4096)` on every documents
    // command), so a pick deep enough to pass the panel still got a refusal sentence back.
    // 173's second-gate law: a control that can offer what the wire refuses is a control that
    // lies. The panel wears the door's number now — and the just-inside side is pinned beside
    // it, so the fix cannot become a gate that refuses what the door would take.
    const base = "D:/deep/";
    const inside = base + "x".repeat(4096 - base.length); // exactly 4096
    const outside = base + "x".repeat(4097 - base.length); // one past
    expect(inside).toHaveLength(4096);
    const picked = (root: string): DocumentsPicked => ({
      root,
      sentence: `picked ${root} — the dialog adds nothing; press add this folder`,
    });
    const enabled = render(stateWith(surface(), null, null, picked(inside)));
    expect(enabled).toMatch(/<button type="submit"(?![^>]*disabled)[^>]*>add this folder<\/button>/);
    const refused = render(stateWith(surface(), null, null, picked(outside)));
    expect(refused).toMatch(/<button type="submit"[^>]*disabled[^>]*>add this folder<\/button>/);
  });
});

describe("the folders and their controls", () => {
  it("one row per standing folder, with the store's own counts on it", () => {
    const html = render(stateWith(surface({ sources: [source()] })));
    expect(html).toContain("D:/Documents");
    expect(html).toContain("14 indexed · 2 failed · 1 skipped · 96 chunks");
    expect(html).toContain(">index<");
    expect(html).toContain(">files<");
    expect(html).toContain(">remove<");
  });

  it("index is greyed while any walk holds the one slot", () => {
    const html = render(stateWith(surface({ running_root: "D:/Other" })));
    // The button exists and is disabled — the refusal is the service's, but the panel greys the
    // press that would certainly meet it.
    expect(html).toMatch(/<button[^>]*disabled[^>]*>index<\/button>/);
    expect(html).toContain("this build walks one folder at a time");
  });

  it("stop sits on the walking root only, and says what it does not undo", () => {
    const html = render(stateWith(surface({ running_root: "D:/Documents" })));
    expect(html).toContain(">stop<");
    expect(html).toContain("A file already being parsed is paid for");
    expect(html).toContain("27 MB PDF");
  });

  it("remove asks first, and the ask says the files stay", () => {
    const html = render(stateWith(surface()));
    expect(html).toContain('data-armed="false"');
    expect(html).toContain(">remove<");
    expect(html).not.toContain("remove rows and vectors, files stay");
    // The disarmed bubble is the one that states the corpus law before the first click.
    expect(html).toContain("The files themselves are never in reach of this " + "button");
  });

  it("the folder whose page is up says `files (shown)`, and its bubble promises the second press hides", () => {
    // ADR-168's ask: a second click returns the label to `files` and cleans the display of the
    // list — and like every other verb in this panel, the press states what it will do before
    // it is made. The hide sentence belongs to the SHOWN posture only: for a folder that is not
    // showing, the next press asks, and promising a hide there would be the label lying twice.
    const html = render(stateWith(surface(), filesPage()));
    expect(html).toContain(">files (shown)<");
    expect(html).toContain("Clicking it again hides this list");
    expect(html).toContain("asks nothing of the backend");
  });

  it("a folder whose page is NOT up still says plain `files` — that press asks, it cannot hide", () => {
    const html = render(
      stateWith(surface({ sources: [source(), source({ root: "E:/Other" })] }), filesPage()),
    );
    // Exactly one button changes its word: the one whose page is up. The other stays an ask.
    expect((html.match(/>files \(shown\)</g) ?? []).length).toBe(1);
    expect(html).toContain(">files<");
  });
});

describe("the file rows", () => {
  it("paint the page for the root that was asked for", () => {
    const html = render(stateWith(surface(), filesPage()));
    expect(html).toContain("Files in");
    expect(html).toContain("D:/Documents/notes.txt");
    expect(html).toContain(">indexed<");
    expect(html).toContain("4210 bytes");
    expect(html).toContain("3 chunks");
    expect(html).toContain('data-status="indexed"');
  });

  it("print the refusal sentence on the row it belongs to, unchanged", () => {
    const html = render(
      stateWith(
        surface(),
        filesPage({
          files: [
            fileRow({
              path: "D:/Documents/scan.pdf",
              status: "skipped",
              chunks: 0,
              error:
                "image-only pages (a scan) get no text from this build, which does not OCR",
            }),
          ],
        }),
      ),
    );
    expect(html).toContain("image-only pages (a scan) get no text from this build, which does not OCR");
    expect(html).toContain('data-status="skipped"');
    // A `skipped` row claims no chunks.
    expect(html).not.toContain("0 chunks");
  });

  it("says so when the page is the first 500 and the counts are not", () => {
    const html = render(stateWith(surface(), filesPage({ truncated: true })));
    expect(html).toContain("first 500 rows");
    expect(html).toContain("14 indexed");
  });

  it("an empty store for the root says so rather than drawing a blank section", () => {
    const html = render(stateWith(surface(), filesPage({ files: [], counts: {} })));
    expect(html).toContain("the store holds no rows for this folder yet");
  });
});

describe("the per-file verbs (ADR-167)", () => {
  /**
   * The buttons of ONE file row, sliced out — the folder rows carry a `remove` too, so a
   * whole-page match would answer the wrong question and pass on the wrong verb. React's
   * static markup puts `aria-describedby` (the Tipped wiring) where a hand-written regex
   * would not guess it; this slices between the actions div and the row's close and leaves
   * attribute order to the assertions that matter.
   */
  function fileRowActions(html: string): string {
    const start = html.indexOf('class="file-row-actions"');
    expect(start, "no file-row actions block rendered").toBeGreaterThan(-1);
    const end = html.indexOf("</li>", start);
    return html.slice(start, end);
  }

  it("puts update and remove on every file row, pressable when nothing walks", () => {
    const actions = fileRowActions(render(stateWith(surface(), filesPage())));
    // React static markup: a pressable button carries no `disabled` at all.
    expect(actions).toContain(">update<");
    const update = actions.match(/<button[^>]*>update<\/button>/)?.[0] ?? "";
    expect(update).not.toContain("disabled");
    const remove = actions.match(/<button[^>]*>remove<\/button>/)?.[0] ?? "";
    expect(remove).toContain('data-armed="false"');
    expect(remove).toContain('class="danger"');
    expect(remove).not.toContain("disabled");
  });

  it("greys both while any walk holds the one slot, and says why for THIS file", () => {
    const html = render(stateWith(surface({ running_root: "D:/Documents" }), filesPage()));
    const actions = fileRowActions(html);
    const update = actions.match(/<button[^>]*>update<\/button>/)?.[0] ?? "";
    const remove = actions.match(/<button[^>]*>remove<\/button>/)?.[0] ?? "";
    expect(update).toContain('disabled=""');
    expect(remove).toContain('disabled=""');
    expect(html).toContain("re-reading this very file");
  });

  it("the update bubble is the incremental rule, not a folder re-walk", () => {
    const html = render(stateWith(surface(), filesPage()));
    expect(html).toContain("its hash is taken first");
    expect(html).toContain("incremental rule");
    expect(html).toContain("Press it after editing the document");
    // The read-only law is printed over the verb that touches the file at all.
    expect(html).toContain("It reads the file and changes none of it.");
  });

  it("the file remove asks first, and the ask says the file stays", () => {
    const html = render(stateWith(surface(), filesPage()));
    expect(html).toContain("Asks first, because this one deletes");
    expect(html).toContain("Not the file — reading is all this build ever does to a corpus.");
  });

  it("a failed row still gets both verbs — update is exactly what its verdict asks for", () => {
    const html = render(
      stateWith(
        surface(),
        filesPage({
          files: [
            fileRow({
              path: "D:/Documents/broken.pdf",
              status: "failed",
              chunks: 0,
              error: "broken.pdf: indexing failed (RuntimeError: embedder refused)",
            }),
          ],
        }),
      ),
    );
    const start = html.indexOf('class="file-row-actions"');
    expect(start).toBeGreaterThan(-1);
    expect(html.slice(start, html.indexOf("</li>", start))).toContain(">update<");
    expect(html.slice(start, html.indexOf("</li>", start))).toContain('data-armed="false"');
  });
});

describe("the folder-agnostic search (ADR-167)", () => {
  it("the Folders section carries one search over every folder at once", () => {
    const html = render(stateWith(surface()));
    expect(html).toContain('class="documents-search"');
    expect(html).toContain("search all indexed files");
    // The needle box starts empty, so the press that would ask for the whole corpus is greyed.
    const search = html.match(/<button[^>]*>search<\/button>/)?.[0] ?? "";
    expect(search).toContain('type="submit"');
    expect(search).toContain('disabled=""');
  });

  it("its bubble says the needle goes to the store, not to a page on screen", () => {
    const html = render(stateWith(surface()));
    expect(html).toContain("EVERY indexed file, in every folder");
    expect(html).toContain("it is not scoped to a folder");
  });

  it("a page answering a query titles itself by the frame's echo, in every folder", () => {
    const html = render(
      stateWith(surface(), filesPage({ root: "", query: "perrin", counts: { indexed: 49 } })),
    );
    expect(html).toContain("Files matching");
    expect(html).toContain(">perrin<");
    expect(html).toContain("in every folder");
    expect(html).not.toContain("Files in");
  });

  it("the truncation sentence says corpus when the page is a search", () => {
    const html = render(
      stateWith(surface(), filesPage({ root: "", query: "perrin", truncated: true })),
    );
    expect(html).toContain("first 500 matching rows across every folder");
    expect(html).toContain("the counts above are the whole corpus");
  });

  it("an empty search says what it searched and what it does not match", () => {
    const html = render(
      stateWith(surface(), filesPage({ root: "", query: "quack", files: [], counts: {} })),
    );
    expect(html).toContain("no indexed file path contains that text");
    expect(html).toContain("names and folders, not file contents");
  });
});

/** The row the settings service sends for this path: not live, patchable, staged by a restart. */
function nightRow(over: Partial<SettingDescription> = {}): SettingDescription {
  return {
    path: "documents.enabled",
    value: false,
    source: "default",
    live: false,
    patchable: true,
    restart_reason: "the night clock is armed at launch, not patched under a running process",
    ...over,
  };
}

describe("the night-walks block (ADR-165)", () => {
  it("the shipped posture: no clock, no hour, and the switch offered with its restart law", () => {
    const html = render(stateWith(surface()));
    expect(html).toContain("Night walks");
    expect(html).toContain("let it walk my folders at night");
    expect(html).not.toContain("stop the nightly walks");
    expect(html).toContain("Nothing reads your folders unless you press index here.");
    expect(html).toContain("No automatic walk — folders are indexed when you press index.");
    // No hour, so no next-walk sentence — and the apply bubble's words must not be mistaken
    // for one: the absent fact is ", next walk <instant>", the clock's own instant.
    expect(html).not.toContain(", next walk ");
    expect(html).not.toContain("At 02:00");
    expect(html).toContain("The night clock is switched off, so that hour will not arrive");
    expect(html).toContain('data-on="false"');
    expect(html).toContain('data-pending="false"');
    expect(html).not.toContain("restart now");
  });

  it("states the hour, the clock's own next instant, and the last fire — only when they exist", () => {
    const armed = render(
      stateWith(
        surface({
          schedule_enabled: true,
          schedule: "02:00",
          next_run_at: "2026-11-10T02:00:00+00:00",
          last_run_at: "2026-11-09T02:00:03+00:00",
        }),
      ),
    );
    expect(armed).toContain("At 02:00, next walk 2026-11-10T02:00:00+00:00.");
    expect(armed).toContain("stop the nightly walks");
    expect(armed).toContain("Last night walk the clock ran started 2026-11-09T02:00:03+00:00.");
    expect(armed).toContain('data-on="true"');
    // An armed clock with no planned instant gets the admission, never a time made up here.
    const unplanned = render(
      stateWith(surface({ schedule_enabled: true, schedule: "02:00" })),
    );
    expect(unplanned).toContain("No walk is planned yet");
    expect(unplanned).not.toContain(", next walk ");
    // No ledger row, no last-fire sentence.
    expect(unplanned).not.toContain("Last night walk the clock ran started");
  });

  it("names the other gate too: a clock armed over retrieval that is off buys refusals", () => {
    const html = render(
      stateWith(
        surface({
          enabled: false,
          sources: [],
          schedule_enabled: true,
          schedule: "02:00",
        }),
      ),
    );
    expect(html).toContain(
      "Retrieval is switched off in Settings too, so even an armed clock would be refused at the hour.",
    );
  });

  it("the idle gate and the catch-up box each say their own piece, and off says the miss stays", () => {
    expect(render(stateWith(surface()))).toContain(
      "the next launch makes that walk up once, through the same idle-only gate",
    );
    expect(render(stateWith(surface({ catch_up: false })))).toContain(
      "A night this machine missed stays missed.",
    );
    const html = render(stateWith(surface()));
    expect(html).toContain("walk automatically at night");
    expect(html).toContain("only when nothing else is running");
    expect(html).toContain("make up a missed night at startup");
    expect(html).toContain('aria-label="what time to walk the folders"');
    // No automatic hour, so the hour box and its apply are refused controls, present but greyed.
    expect(html).toMatch(/<input[^>]*type="time"[^>]*disabled/);
    expect(html).toMatch(/<button[^>]*disabled[^>]*>set time<\/button>/);
  });

  it("shows both values when the switch is staged, and offers the undo plus the restart", () => {
    const html = renderWithRow(
      stateWith(surface()),
      nightRow({ value: false, pending: true, has_pending: true }),
    );
    expect(html).toContain("put the night clock back as it runs");
    expect(html).not.toContain("let it walk my folders at night");
    expect(html).toContain('data-pending="true"');
    expect(html).toContain("Saved, and the next launch will start these walks on its own at night");
    expect(html).toContain("This process still has no night clock");
    expect(html).toContain("restart now");
  });

  it("says which way an undo is staged, when the running value is the armed one", () => {
    const html = renderWithRow(
      stateWith(surface({ schedule_enabled: true })),
      nightRow({ value: true, pending: false, has_pending: true }),
    );
    expect(html).toContain("the next launch will walk only when you press index");
    expect(html).toContain("This process still holds a night clock");
    expect(html).toContain("restart now");
  });

  it("a row the backend will not patch is a sentence, not a control", () => {
    const html = renderWithRow(stateWith(surface()), nightRow({ patchable: false }));
    expect(html).not.toContain("let it walk my folders at night");
    expect(html).not.toContain("restart now");
    expect(html).toContain(
      "the night clock is armed at launch, not patched under a running process",
    );
    expect(html).toContain("the settings panel has no control for it either");
  });
});

describe("no control without a bubble", () => {
  it("every control in every reachable state is described", () => {
    for (const state of [
      stateWith(null),
      stateWith(surface({ enabled: false, extra_present: false, sources: [] })),
      stateWith(surface({ running_root: "D:/Documents", stopping: true }), null, progress()),
      stateWith(surface({ points_count: 12, database: "ok", problem: "x", last_run: lastRun() })),
      stateWith(surface({ running_root: "D:/Documents" }), filesPage(), progress()),
      // The night clock armed and mid-plan, and one with the switch refused: both draw new
      // controls, and every one of them has to be under a bubble (ADR-165).
      stateWith(
        surface({
          schedule_enabled: true,
          schedule: "02:00",
          idle_only: false,
          catch_up: false,
          next_run_at: "2026-11-10T02:00:00+00:00",
          last_run_at: "2026-11-09T02:00:00+00:00",
        }),
      ),
    ]) {
      expect(untippedControls(render(state))).toEqual([]);
    }
    for (const row of [
      nightRow({ pending: true, has_pending: true }),
      nightRow({ patchable: false }),
    ]) {
      expect(untippedControls(renderWithRow(stateWith(surface()), row))).toEqual([]);
    }
  });

  it("no two controls share a bubble", () => {
    const html = render(
      stateWith(surface({ sources: [source(), source({ root: "D:/Other" })] })),
    );
    expect(duplicateTooltipIds(html)).toEqual([]);
  });

  it("no bubble sits inside the label that names its control", () => {
    // (E2, 2026-11-12 audit) This panel held FOUR controls whose bubble sat inside their own
    // `<label>` — the search box and the three night-walk checkboxes — so the whole "why"
    // sentence was their accessible name. The label wraps for layout; the name must come from
    // the control itself (see `labelStainedControls`). One plain render carries all four.
    for (const html of [
      render(stateWith(surface())),
      render(stateWith(surface({ schedule: "02:30", schedule_enabled: true }))),
    ]) {
      expect(labelStainedControls(html)).toEqual([]);
    }
  });

  it("lets Escape abandon an edit in EITHER typed box, not just the search one (E5)", () => {
    // (E5, 2026-11-12 audit) Since 172 retired the add box this drawer has exactly TWO text
    // boxes: the keywords box and the nightly-walk time box. The Escape guard covered only
    // `.documents-search`, so Escape pressed over a half-typed hour closed the whole drawer —
    // the "panel closing out from under a live edit" the guard's own comment rails against,
    // aimed at the search box and leaving its twin naked. A static render cannot press keys,
    // so this is a source pin: find the ONE Escape guard in the file by its shape and demand
    // its selector list name both boxes. If the guard is ever rewritten into a different
    // shape, the first expect fails and says to come re-pin — it does not pass on an absent
    // match. The live press stays the window tier's witness (the house probe's Escape law).
    const guard = panelSource.match(
      /const inField =[\s\S]*?closest\("([^"]*)"\)[\s\S]*?if \(event\.key === "Escape"/,
    );
    expect(
      guard,
      "the drawer's Escape guard no longer has the shape this pin reads — go look at the keydown effect and re-pin it",
    ).not.toBeNull();
    expect(guard![1]).toContain(".documents-search");
    expect(guard![1]).toContain(".documents-schedule");
  });
});
