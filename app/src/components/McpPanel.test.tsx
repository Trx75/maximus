import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { imeComposing, McpPanel, ToolList, copyableName } from "./McpPanel";
// The panel's own source, through Vite's `?raw` — the same route `SettingsPanel.test.tsx` takes for
// a keydown handler this suite cannot fire without a jsdom.
import mcpPanelSource from "./McpPanel.tsx?raw";
import {
  deriveDelegation,
  deriveMcp,
  initialState,
  type McpCatalogHeld,
  type McpNotice,
  type McpUpdateHeld,
} from "../state/reducer";
import type {
  DelegationStatus,
  McpCatalogEnv,
  McpCatalogHit,
  McpServerDefinition,
  McpSurface,
  McpToolRow,
  McpUpdate,
  SettingDescription,
} from "../lib/protocol";
import { duplicateTooltipIds, untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `JobsPanel.test.tsx`. The claims here are about which rows and which controls the panel draws for a
 * given surface, and what it says beside each. What a click sends, and what the backend does with a
 * definition, are the backend's tests; the armed two-step removal lives in component state this render
 * cannot reach, and is measured in the real window by `scripts/webview-probe.mjs`.
 */
/** A definition as it arrives on the wire — snake_case, because that is the backend's spelling. */
function server(over: Partial<McpServerDefinition> = {}): McpServerDefinition {
  return {
    name: "playwright",
    command: "npx",
    args: ["@playwright/mcp@0.0.33"],
    // A row this app starts rather than dials (ADR-133). A remote row overrides all three: the
    // panel prints its address where this one prints a command line, and its header *names* where
    // this one prints environment names.
    transport: "stdio",
    url: "",
    header_keys: [],
    source: "maximus",
    enabled: true,
    connected: true,
    tools: 24,
    package: "@playwright/mcp@0.0.33",
    problem: "",
    editable: true,
    // A pinned package row this build owns: the update control belongs on it (ADR-088). Rows where
    // it does not — a path command, a foreign configuration — override this to false.
    updatable: true,
    env_keys: [],
    note: "the browser the assistant drives",
    // Unlimited by default, which is what every row written before ADR-091 says and what a read-only
    // row always says. A row that carries numbers overrides them.
    max_concurrent: 0,
    min_gap_ms: 0,
    // Not allowed in head mode and not exempt, which is what a row added after ADR-092 defaults to
    // and what the panel draws the "Head" switch for. The browser row and a desktop server override
    // `head_exempt`; a granted row overrides `head_allowed`.
    head_allowed: false,
    head_exempt: false,
    ...over,
  };
}

/** One advertised tool as it arrives on the wire — the panel's one-by-one menu (ADR-068). */
function toolRow(over: Partial<McpToolRow> = {}): McpToolRow {
  return {
    server: "playwright",
    tool: "browser_navigate",
    effect: "reversible-write",
    enabled: true,
    offered: true,
    reason: "",
    ...over,
  };
}

function surface(over: Partial<McpSurface> = {}): McpSurface {
  return {
    servers: [server()],
    tools: [],
    problems: [],
    path: "C:\\Users\\user\\AppData\\Local\\Maximus\\mcp_servers.toml",
    applied: "live",
    dismissed: [],
    ...over,
  };
}

/** One environment variable as the registry described it (ADR-082) — a name, never a value. */
function catalogEnv(over: Partial<McpCatalogEnv> = {}): McpCatalogEnv {
  return {
    name: "GITHUB_TOKEN",
    required: true,
    secret: true,
    description: "a personal access token",
    default: "",
    ...over,
  };
}

/**
 * One registry hit, shaped like the real thing (ADR-082).
 *
 * The defaults are a copy of what the live registry answered for `ai.2kw/mcp-server` on 2026-10-22:
 * an npm package with a pinned version, one required secret variable, and the command line this
 * build derived from it.
 */
function catalogHit(over: Partial<McpCatalogHit> = {}): McpCatalogHit {
  return {
    registry_name: "io.github.2kw.mcp-server",
    title: "2kw MCP Server",
    version: "1.4.2",
    description: "a server that does the thing",
    status: "active",
    repository: "https://github.com/2kw/mcp-server",
    registry_type: "npm",
    identifier: "@2kw/mcp-server",
    // Not an `mcpb` entry: no installable file and no published digest (ADR-154). A bundle hit
    // overrides both, together with `registry_type`.
    bundle_url: "",
    bundle_sha256: "",
    server_name: "mcp-server",
    // A package hit: the draft is a command line, so `url` is empty (ADR-133). A remote hit
    // overrides `transport` and `url` and leaves the command empty.
    transport: "stdio",
    command: "npx",
    args: ["-y", "@2kw/mcp-server@1.4.2"],
    url: "",
    env: [catalogEnv()],
    needs: ["GITHUB_TOKEN"],
    note: "from the MCP registry: io.github.2kw.mcp-server 1.4.2",
    problem: "",
    name_taken: false,
    ...over,
  };
}

/**
 * A remote hit (ADR-133), shaped like the measured `ac.inference.sh/mcp` entry: two
 * `streamable-http` remotes and no package at all.
 *
 * Until 2026-11-01 that entry never reached this page — it was dropped in the backend as a server
 * this build could not start, which is the limitation the author asked to remove. The draft is an
 * address, and the one thing only a person can supply is the header the endpoint asks for, which
 * the registry does not name.
 */
function remoteHit(over: Partial<McpCatalogHit> = {}): McpCatalogHit {
  return catalogHit({
    registry_name: "ac.inference.sh/mcp",
    title: "inference.sh",
    registry_type: "",
    identifier: "",
    server_name: "inference-sh",
    transport: "streamable-http",
    command: "",
    args: [],
    url: "https://sh.inference.ac",
    env: [],
    needs: [
      "this is a server running somewhere else: if it asks for a token that goes in the headers " +
        "box, and the registry does not say what it asks for",
    ],
    note: "from the MCP registry as ac.inference.sh/mcp at 1.0.0 (remote streamable-http server)",
    ...over,
  });
}

/**
 * An `mcpb` hit (ADR-154), shaped like what the live registry answers for one — measured
 * 2026-11-07: 73 of the first 6000 entries, each with `identifier` the https URL of the file in a
 * GitHub release and `fileSha256` the digest of those bytes. There is no command line and no
 * address: the manifest inside the file decides the command at install time, against this
 * machine's runtimes, so the backend's own `problem` sentence ends by saying what to press. The
 * url and digest here are the pair `backend/tests/test_server_ws.py` puts through the real
 * install command end to end.
 */
function bundleHit(over: Partial<McpCatalogHit> = {}): McpCatalogHit {
  return catalogHit({
    registry_name: "io.github.ac.hello",
    title: "hello",
    version: "1.0.0",
    description: "an MCP Bundle: what starts it is written in the manifest inside the file",
    repository: "https://github.com/ac/hello",
    registry_type: "mcpb",
    identifier: "https://github.com/ac/hello/releases/download/v1/hello.mcpb",
    bundle_url: "https://github.com/ac/hello/releases/download/v1/hello.mcpb",
    bundle_sha256: "ab".repeat(32),
    server_name: "hello",
    // Nothing to prefill, on either form — which is why this hit gets a chip of its own instead
    // of `use this`.
    command: "",
    args: [],
    env: [],
    needs: [],
    note: "from the MCP registry: io.github.ac.hello 1.0.0",
    problem:
      "this is an MCP Bundle (.mcpb) file: there is no command line to prefill, its manifest " +
      "decides that at install time — press install bundle",
    ...over,
  });
}

/** One registry answer, held the way the reducer holds it: with the moment it arrived. */
function catalog(over: Partial<McpCatalogHeld> = {}): McpCatalogHeld {
  return {
    query: "2kw",
    hits: [catalogHit()],
    error: "",
    detail: "",
    took_ms: 3400,
    seen: 12,
    distinct: 4,
    dropped: 2,
    shown: 1,
    capped: 0,
    age_s: 0,
    at: 1_730_000_000_000,
    ...over,
  };
}

/**
 * One update receipt, held the way the reducer holds it: with the moment it arrived (ADR-088).
 *
 * The `detail` is the backend's own sentence, so the fixtures quote the sentences
 * `mcp/update.py` actually writes rather than a paraphrase of them — a panel test that invents its
 * own wording would pass while the real one read badly.
 */
function update(over: Partial<McpUpdateHeld> = {}): McpUpdateHeld {
  return {
    name: "playwright",
    package: "@playwright/mcp@0.0.83",
    latest: "0.0.84",
    outcome: "updated",
    detail:
      "installed @playwright/mcp 0.0.83 → 0.0.84 into C:\\Maximus\\app, " +
      "and the browser server was restarted on it",
    applied: "live",
    index: "npm",
    took_ms: 21400.5,
    at: 1_730_000_000_000,
    ...over,
  };
}

/** A worker surface as it arrives on the wire — snake_case, because that is the backend's spelling. */
function delegationStatus(over: Partial<DelegationStatus> = {}): DelegationStatus {
  return {
    available: true,
    enabled: true,
    entry: "worker",
    armed: true,
    connected: true,
    cwd: "D:\\work\\scratch",
    timeout_s: 300,
    max_output_chars: 8000,
    max_per_turn: 1,
    inference: "external",
    problems: [],
    ...over,
  };
}

function render(over: {
  panel?: McpSurface | null;
  delegation?: DelegationStatus | null;
  notice?: McpNotice | null;
  online?: boolean;
  canAdd?: boolean;
  canSearch?: boolean;
  canBundles?: boolean;
  catalog?: McpCatalogHeld | null;
  searching?: boolean;
  update?: McpUpdateHeld | null;
  updating?: string;
  registerRow?: SettingDescription | null;
  allowRow?: SettingDescription | null;
  canClassify?: boolean;
  classifyRow?: SettingDescription | null;
  restarting?: boolean;
} = {}): string {
  const panel = over.panel === undefined ? surface() : over.panel;
  return renderToStaticMarkup(
    <McpPanel
      panel={deriveMcp({
        ...initialState,
        link: { state: "open" as const, attempts: 0 },
        mcp: panel,
        mcpNotice: over.notice ?? null,
        mcpCatalog: over.catalog ?? null,
        mcpSearching: over.searching ?? false,
        mcpUpdate: over.update ?? null,
        mcpUpdating: over.updating ?? "",
      })}
      delegation={deriveDelegation({
        ...initialState,
        delegation: over.delegation ?? null,
      })}
      online={over.online ?? true}
      canAdd={over.canAdd ?? true}
      canSearch={over.canSearch ?? true}
      canBundles={over.canBundles ?? true}
      onAdd={vi.fn()}
      onAddRemote={vi.fn()}
      onInstallBundle={vi.fn()}
      onSearch={vi.fn()}
      onRemove={vi.fn()}
      onUpdate={vi.fn()}
      onDismissUpdate={vi.fn()}
      onSetEnabled={vi.fn()}
      onSetHead={vi.fn()}
      onSetLimits={vi.fn()}
      onSetDismissed={vi.fn()}
      onSetTool={vi.fn()}
      onGrantTool={vi.fn()}
      onSetClassify={vi.fn()}
      canClassify={over.canClassify ?? false}
      classifyRow={over.classifyRow ?? null}
      registerRow={over.registerRow ?? null}
      allowRow={over.allowRow ?? null}
      restarting={over.restarting ?? false}
      onRestart={vi.fn()}
      onRefresh={vi.fn()}
      onDismissNotice={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

/**
 * One of the two settings rows a grant reads (ADR-051).
 *
 * `value` is what this process runs with and `pending` what the next launch would use, so passing
 * them is how a test says "the grant is in force" or "the grant is saved and waiting" without the
 * panel having clicked anything. A row with no `pending` is the backend's way of saying nothing is
 * staged, which is not the same as a staged empty list.
 */
function settingRow(path: string, value: string[], pending?: string[]): SettingDescription {
  return {
    path,
    value,
    source: "default",
    live: false,
    patchable: true,
    restart_reason: "staged, and the next launch will use it",
    ...(pending === undefined ? {} : { pending, has_pending: true }),
  };
}

/** The pair, for the tool the grant tests are about. */
function grantRows(running: [string, string] | null, staged: [string, string] | null) {
  const qualified = (tool: string) => `playwright:${tool}`;
  const model = (tool: string) => `playwright_${tool}`;
  return {
    registerRow: settingRow(
      "mcp.register_tools",
      running === null ? [] : [qualified(running[0])],
      staged === null ? undefined : [qualified(staged[0])],
    ),
    allowRow: settingRow(
      "permissions.allow",
      running === null ? [] : [model(running[1])],
      staged === null ? undefined : [model(staged[1])],
    ),
  };
}

/** A tool the code-execution gate refused, as the backend reports it. */
function gatedRow(tool = "browser_run_code_unsafe"): McpToolRow {
  return toolRow({ tool, effect: "code-execution", offered: false, reason: "code-execution" });
}

/**
 * The tool list on its own, open.
 *
 * Inside the panel the list is collapsed until the person opens that one row, and a static render
 * cannot click — so the rows are drawn through the component that draws them, with the same
 * `McpServerView` the panel would hand it. What the collapsed state looks like is asserted on the
 * panel render above; what a click sends is the backend's test.
 */
function renderTools(
  rows: McpToolRow[],
  online = true,
  settings: {
    registerRow: SettingDescription | null;
    allowRow: SettingDescription | null;
    canClassify?: boolean;
    classifyRow?: SettingDescription | null;
  } = grantRows(null, null),
  restarting = false,
): string {
  const panel = deriveMcp({
    ...initialState,
    link: { state: "open" as const, attempts: 0 },
    mcp: surface({ tools: rows }),
  });
  if (panel === null) throw new Error("a surface with servers must derive a panel");
  return renderToStaticMarkup(
    <ToolList
      entry={panel.servers[0]}
      online={online}
      open
      onToggle={vi.fn()}
      onSetTool={vi.fn()}
      onGrantTool={vi.fn()}
      onSetClassify={vi.fn()}
      canClassify={settings.canClassify ?? false}
      classifyRow={settings.classifyRow ?? null}
      registerRow={settings.registerRow}
      allowRow={settings.allowRow}
      restarting={restarting}
      onRestart={vi.fn()}
    />,
  );
}

/**
 * The `[mcp].classify` settings row (ADR-157).
 *
 * Same shape as `settingRow`, except the value is a mapping from `<server>:<tool>` to a tier, not
 * a list — which is exactly what the backend's row carries, and what the picker reads. Pass
 * `pending` to say "the next launch would build this table"; omit it to say nothing is staged.
 */
function classifyRow(
  value: Record<string, string>,
  pending?: Record<string, string>,
): SettingDescription {
  return {
    path: "mcp.classify",
    value,
    source: "default",
    live: false,
    patchable: true,
    restart_reason: "the effect table is built when a server's tools are first read",
    ...(pending === undefined ? {} : { pending, has_pending: true }),
  };
}

/** A tool the classifier refused as unclassified — the Corresync shape, one of ninety-one. */
function refusedRow(tool = "mystery_tool"): McpToolRow {
  return toolRow({ tool, effect: "unclassified", offered: false, reason: "unclassified" });
}

function notice(over: Partial<McpNotice> = {}): McpNotice {
  return {
    kind: "applied",
    at: 1_730_000_000,
    name: "playwright",
    applied: "restart",
    reason: "",
    fields: ["args"],
    ...over,
  };
}

describe("the tool-server panel", () => {
  it("still draws its header, and still describes it, when the backend has no panel to report", () => {
    // The drawer is opened by a chip that existed in a newer backend, so the honest state is a panel
    // that says so and can still be closed — and the close button is the one control that has to work.
    const html = render({ panel: null });
    expect(html).toContain("older than this build of the UI");
    expect(untippedControls(html)).toEqual([]);
  });

  it("separates a definition this build wrote from one it only read", () => {
    const html = render({
      panel: surface({
        servers: [
          server(),
          server({
            name: "github",
            source: "claude-user",
            editable: false,
            connected: false,
            tools: 0,
            package: "",
            command: "docker",
            args: ["run", "-i", "--rm", "mcp/github"],
            env_keys: ["GITHUB_PERSONAL_ACCESS_TOKEN"],
            note: "",
          }),
        ],
      }),
    });
    expect(html).toContain("2 servers");
    expect(html).toContain("1 defined here");
    // The read-only entry is listed and named by where it came from: hiding it would make "why is
    // there no browser" unanswerable, and editing it would be editing someone else's file.
    expect(html).toContain("claude-user");
    // The environment is named by key only. A token is reported as present, never as a value.
    expect(html).toContain("GITHUB_PERSONAL_ACCESS_TOKEN");
    expect(untippedControls(html)).toEqual([]);
  });

  it("states each row's state once, on the row, in the words the row says", () => {
    // The bar down a row's left is coloured by this attribute (ADR-080), so the attribute and the
    // sentence beside it are two statements of one fact and have to come from one decision. A static
    // render cannot see a colour — that half is measured in the real window — but it can see that the
    // row names its state, and which of exactly three spellings exists.
    const up = render();
    expect(up).toContain('data-state="connected"');
    expect(up).toContain("connected · 24 advertised");

    const down = render({ panel: surface({ servers: [server({ connected: false, tools: 0 })] }) });
    expect(down).toContain('data-state="not-connected"');
    expect(down).toContain(">not connected</span>");

    const off = render({
      panel: surface({ servers: [server({ enabled: false, connected: false, tools: 0 })] }),
    });
    expect(off).toContain('data-state="off"');
    expect(off).toContain(">off</span>");

    for (const html of [up, down, off]) {
      expect(html.match(/data-state="/g)).toHaveLength(1);
    }
    expect(untippedControls(up)).toEqual([]);
  });

  it("gives two servers whose names differ only in punctuation two separate bubbles", () => {
    // These names are not written in this file. They come from a TOML a person edits, or from a
    // registry entry, and `web.search` and `web_search` are both legal. The ids beside the rows are
    // built out of them — `mcp_${entry.name}_enabled`, `_remove`, `_tools` — so a sanitizer that
    // only replaces punctuation makes both rows emit a tooltip with the same id, and the second
    // row's `aria-describedby` reads the first row's sentence. That is a description which is wrong
    // rather than missing, and it is the one failure the untipped audit cannot see: it collects the
    // ids into a set, so a duplicated id still looks like it resolves.
    const html = render({
      panel: surface({
        servers: [
          server({ name: "web.search" }),
          server({ name: "web_search", tools: 7, package: "@acme/web-search@1.0.0" }),
        ],
      }),
    });
    expect(duplicateTooltipIds(html)).toEqual([]);
    expect(untippedControls(html)).toEqual([]);
  });

  it("offers the same switch on a row it cannot edit, and says where that switch is written", () => {
    // The row this build cannot edit is the one that used to have no switch at all: the browser this
    // build assembled, and any server found in another tool's configuration. Turning one of those off
    // cannot mean editing the file that declares it, so the bubble has to say the decision is recorded
    // here instead — a control whose explanation describes an edit the backend refuses to make is a
    // control that reads as broken the first time someone checks it.
    const html = render({
      panel: surface({
        servers: [
          server({ name: "playwright", source: "browser", editable: false }),
          server({ name: "github", source: "claude-user", editable: false }),
        ],
      }),
    });
    expect(html).toContain("turn off");
    expect(html.match(/turn off/g)).toHaveLength(2);
    expect(html).toContain("the file that declares this server is read and never written");
    // And the row that is off says so, with the reason, rather than disappearing from the list.
    const off = render({
      panel: surface({
        servers: [server({ name: "github", source: "claude-user", editable: false, enabled: false,
          connected: false, tools: 0, problem: "disabled — this build does not start it" })],
      }),
    });
    expect(off).toContain("disabled — this build does not start it");
    expect(off).toContain("turn on");
    expect(off).toContain("Allows this server again");
    expect(untippedControls(html)).toEqual([]);
    expect(untippedControls(off)).toEqual([]);
  });

  it("removes the row this build assembled itself, and goes on naming it afterwards", () => {
    // The browser row has no definition to delete — its command line is assembled at startup from
    // a runtime and a browser found on this machine — so `mcp.remove` refuses it, and the panel used
    // to offer only "copy to mine", which is not a removal. It now offers the same two-step remove
    // as an owned row, over a different act: stop assembling, stop listing, keep the name so the row
    // can come back (ADR-081). A row found in another tool's configuration keeps the copy, because
    // the declaration is a fact about that other tool and this list is the only place it is visible.
    const html = render({
      panel: surface({
        servers: [
          server({ name: "playwright", source: "browser", editable: false }),
          server({
            name: "github",
            source: "claude-user",
            editable: false,
            connected: false,
            tools: 0,
          }),
        ],
      }),
    });
    expect(html.match(/>remove</g)).toHaveLength(1);
    expect(html).toContain("no definition to delete here");
    expect(html).toContain("copy to mine");
    expect(html).not.toContain("bring back");

    // The two removals share a button and must not share a promise: this one is about a definition.
    const owned = render();
    expect(owned).toContain(">remove<");
    expect(owned).toContain("definition this app wrote can be removed here");
    expect(owned).not.toContain("copy to mine");

    // A dismissed name is not a row. It has no bar, no state and no switch — only its name, said by
    // the panel rather than by a server, and the one control that puts the row back.
    const gone = render({
      panel: surface({ servers: [server({ name: "filesystem" })], dismissed: ["playwright"] }),
    });
    expect(gone).toContain('<span class="server-dismissed-item"><code>playwright</code>');
    expect(gone).toContain("removed from this list");
    expect(gone).toContain("bring back");
    expect(gone).toContain("mcp_playwright_bring_back");
    expect(gone).toContain("not this button");
    expect(untippedControls(html)).toEqual([]);
    expect(untippedControls(owned)).toEqual([]);
    expect(untippedControls(gone)).toEqual([]);
  });

  it("says what went wrong with a server, beside that server", () => {
    const html = render({
      panel: surface({
        servers: [server({ connected: false, tools: 0, problem: "the command was not found on PATH" })],
      }),
    });
    expect(html).toContain("the command was not found on PATH");
    expect(untippedControls(html)).toEqual([]);
  });

  it("draws no add form over a build that has nowhere to write", () => {
    // Both forms: the local one and the streamable-http one added on 2026-11-01. A build with no
    // definitions file has nowhere to write either kind of row, so neither is drawn over it.
    const html = render({ canAdd: false });
    expect(html).not.toContain("server-form");
    expect(html).not.toContain("mcp_add");
    expect(html).not.toContain("mcp_remote_url");
    // The list is still there, and still described: read-only is not empty.
    expect(html).toContain("playwright");
    expect(untippedControls(html)).toEqual([]);
  });

  it("reports the last change and what came of it, in the words the backend used", () => {
    // "saved" and "running" are different promises, and the notice is where the difference is stated:
    // `applied: "restart"` has to come out as the sentence that says the next start, not as a success.
    expect(render({ notice: notice() })).toContain("used the next time the tool servers start");
    const rejected = render({
      notice: notice({ kind: "rejected", reason: "the name is already taken", applied: "" }),
    });
    expect(rejected).toContain("the name is already taken");
    expect(untippedControls(rejected)).toEqual([]);
  });

  it("says it is not connected, and keeps the close button described while it says so", () => {
    const html = render({ online: false });
    expect(html).toContain("nothing live to read or change");
    expect(untippedControls(html)).toEqual([]);
  });

  it("keeps the tool switches behind one toggle, so a server row stays readable", () => {
    // The desktop server advertises 21 tools. Twenty-one switches above the fold would bury the
    // one control that starts and stops the server, so the list is one click away — and the click
    // is labelled with what it opens, which is the only number that makes opening it worthwhile.
    const html = render({
      panel: surface({
        tools: [
          toolRow(),
          toolRow({ tool: "browser_snapshot", effect: "read-only" }),
          toolRow({
            tool: "browser_run_code_unsafe",
            effect: "code-execution",
            offered: false,
            reason: "code-execution",
          }),
        ],
      }),
    });
    expect(html).toContain("tools (3)");
    expect(html).not.toContain("browser_run_code_unsafe");
    expect(untippedControls(html)).toEqual([]);
  });

  it("offers no tool menu at all for a server that never answered", () => {
    // An empty menu must not be readable as "this server offers nothing". The advertised count the
    // backend reports is still printed on the row; the switches wait for the advertisement.
    const html = render({
      panel: surface({ servers: [server({ connected: false, tools: 0 })], tools: [] }),
    });
    expect(html).not.toContain("tools (");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says on the row why the tool switches are missing from it", () => {
    // The absence of a menu is the thing a person asks about — "I enabled it and there is no ACL
    // menu" — and the panel has never said why. Saying it is not the same as drawing an empty
    // menu: the switches really do not exist until the server names its tools.
    const html = render({
      panel: surface({ servers: [server({ connected: false, tools: 0 })], tools: [] }),
    });
    expect(html).toContain("Its tools are listed here once the server answers");
    expect(html).toContain("absent rather than empty");
    expect(untippedControls(html)).toEqual([]);
  });

  it("offers a way to try again on a row that is switched on and not connected", () => {
    // "Enabled" and "not connected" are not a contradiction: a start that failed leaves the
    // person's decision in place. Until this the only control on such a row was "turn off", which
    // is the opposite of what the row is asking for, and retrying meant throwing the switch twice.
    // What the click sends is the enable command again; what the backend does with a second enable
    // for a server it already holds is the backend's test.
    const html = render({
      panel: surface({
        servers: [
          server({
            name: "metered",
            connected: false,
            tools: 0,
            problem: "metered: McpError: Connection closed — the server was not started",
          }),
        ],
      }),
    });
    expect(html).toContain("start again");
    expect(html).toContain("without switching it off first");
    expect(html).toContain("mcp_metered_retry");
    expect(untippedControls(html)).toEqual([]);
  });

  it("does not offer to start again a server that is up, or one that was switched off", () => {
    // The button is for a row that is asking for a start. A connected row is not asking, and an off
    // row already has its "turn on", which is the same command with a different meaning.
    expect(render()).not.toContain("start again");
    const off = render({
      panel: surface({ servers: [server({ enabled: false, connected: false, tools: 0 })] }),
    });
    expect(off).not.toContain("start again");
    expect(off).toContain("turn on");
    expect(off).not.toContain("Its tools are listed here once the server answers");
    expect(untippedControls(off)).toEqual([]);
  });

  it("draws a switch for every advertised tool, including the ones it refuses to offer", () => {
    // 25 advertised, 2 refused before this panel was ever asked. A list built from the offer would
    // show 23 switches and leave the person to find the other two by trying them.
    const html = renderTools([
      toolRow(),
      toolRow({ tool: "browser_snapshot", effect: "read-only" }),
      toolRow({
        tool: "browser_run_code_unsafe",
        effect: "code-execution",
        offered: false,
        reason: "code-execution",
      }),
      toolRow({
        tool: "browser_mystery",
        effect: "unclassified",
        enabled: false,
        offered: false,
        reason: "off",
      }),
    ]);
    expect(html).toContain("<code>browser_run_code_unsafe</code>");
    expect(html).toContain("runs arbitrary code");
    expect(html).toContain("switched off in this panel");
    expect(html).toContain('data-offered="false"');
    // The two states a row can be in are different controls, and the panel says which it is showing.
    expect(html).toContain("disallow");
    expect(html).toContain(">allow<");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says before the click when a switch cannot make a tool available", () => {
    // A tool the classification table refused stays refused whatever this switch says. A bubble
    // promising to take it away — or to give it back — would describe an action the backend does not
    // take, and the row would read as a control that is broken rather than one that is blocked.
    // The code-execution case used to be here as well; it has its own control now (ADR-108), and
    // the switch is not drawn on a row that control belongs to.
    const refused = renderTools([
      toolRow({
        tool: "browser_mystery",
        effect: "unclassified",
        offered: false,
        reason: "unclassified",
      }),
    ]);
    expect(refused).toContain("is not offered to the model for another reason");
    expect(refused).toContain("will not make the tool available");
    expect(refused).toContain("[mcp].classify");

    // The other unoffered state is the person's own veto, and there the switch really does put it
    // back — which is only safe because the tool was classified when the server advertised it.
    const vetoed = renderTools([
      toolRow({ tool: "browser_navigate", enabled: false, offered: false, reason: "off" }),
    ]);
    expect(vetoed).toContain("Puts browser_navigate back in front of the model");
    expect(vetoed).toContain("cannot bring in a");
  });

  it("counts the switches into a sentence the toggle can be asked about", () => {
    const html = renderTools([
      toolRow(),
      toolRow({ tool: "browser_snapshot", effect: "read-only" }),
      toolRow({
        tool: "browser_mystery",
        effect: "read-only",
        enabled: false,
        offered: false,
        reason: "off",
      }),
      toolRow({
        tool: "browser_run_code_unsafe",
        effect: "code-execution",
        offered: false,
        reason: "code-execution",
      }),
    ]);
    expect(html).toContain("2 offered to the model");
    expect(html).toContain("1 switched off here");
    expect(html).toContain("1 refused before this panel was asked");
    // The promise the whole menu makes, in one sentence — and the one exception stated in it rather
    // than left out, because a sentence that says "this cannot widen" above a button that can is a
    // sentence the person stops believing (ADR-108).
    expect(html).toContain("it cannot add a server or a command line");
    expect(html).toContain("effect is code-execution");
  });

  it("leaves every tool switch dead while the link is down", () => {
    const html = renderTools([toolRow()], false);
    expect(html).toContain("disabled");
    expect(untippedControls(html)).toEqual([]);
  });

  it("offers the grant on a row the code-execution gate refused, and names what the click writes", () => {
    // The sentence beside this row used to be a chore: two keys in a file, printed next to a button
    // labelled "allow" that wrote neither (ADR-108). The click writes them now, so the bubble has to
    // say which two names go into which list — a person deciding whether arbitrary code may run is
    // entitled to know what they agreed to before the click rather than from the diff afterwards.
    // Those two spelled names are also what pins this page's copy of the backend's spellings: change
    // `grant.py` and this assertion is where the panel starts describing entries it does not write.
    const html = renderTools([gatedRow()]);
    expect(html).toContain('data-grant="none"');
    expect(html).toContain(">allow<");
    // The row's own switch is not drawn here. There is nothing in front of the model to take away,
    // and a switch that records an answer about a tool nobody is offering is the control this row
    // existed to complain about.
    expect(html).not.toContain("disallow");
    expect(html).toContain("playwright:browser_run_code_unsafe in [mcp].register_tools");
    expect(html).toContain("playwright_browser_run_code_unsafe in [permissions].allow");
    expect(html).toContain("press allow to save the two entries the next launch reads");
    // The consequence in both halves. Naming only the cardless half would describe `run_command`
    // in the same breath as `evaluate`, which is how one gets granted believing the other is
    // covered. A2 (2026-11-12 audit) retold the worker half: the card stands on every call UNTIL
    // the person answers one of those cards with "allow for this session", so these pins quote
    // the retold law, and the cardless half rides byte-unchanged beside them.
    expect(html).toContain("delegated worker gets a card on every call");
    expect(html).toContain("until you answer one of those cards");
    expect(html).toContain("later calls then run on that grant");
    expect(html).toContain("any other tool then runs with no card in front of it");
    expect(untippedControls(html)).toEqual([]);
  });

  it("shows a staged grant as saved and waiting, with the restart and the undo both offered", () => {
    // The grant is written and not in force, and the row has to say both. A row that read "allowed"
    // here would be claiming the tool is offered when this process is still refusing it; a row that
    // read "refused" with no control would leave the saved pair editable only from the file.
    const staged = grantRows(null, ["browser_run_code_unsafe", "browser_run_code_unsafe"]);
    const html = renderTools([gatedRow()], true, staged);
    expect(html).toContain('data-grant="staged"');
    expect(html).toContain("saved in this app");
    expect(html).toContain("saved for the next restart of the assistant");
    expect(html).toContain("restart now");
    expect(html).toContain("put it back");
    expect(html).not.toContain("disallow");
    expect(untippedControls(html)).toEqual([]);

    // A restart this window already asked for is greyed out rather than offered a second time: the
    // process is on its way, and a second press would queue behind the first with no word about it.
    expect(renderTools([gatedRow()], true, staged, true)).toContain("restarting…");
  });

  it("draws the revoke beside the switch on a tool the grant is in force for, and says which undoes what", () => {
    // Two controls on one row, because they undo two different things: the switch hides the tool from
    // the model now and leaves the permission in the file, and the revoke takes the permission out of
    // the file and waits for the next launch. A person who pressed the wrong one and was told nothing
    // would find the tool back in front of the model after a restart.
    const html = renderTools(
      [toolRow({ tool: "browser_evaluate", effect: "code-execution" })],
      true,
      grantRows(["browser_evaluate", "browser_evaluate"], null),
    );
    expect(html).toContain('data-grant="in-effect"');
    expect(html).toContain(">revoke<");
    expect(html).toContain("disallow");
    expect(html).toContain("It does not take the permission back");
    expect(html).toContain("Takes playwright:browser_evaluate out of [mcp].register_tools");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says so when a revoke leaves the tool in force here and its removal saved for the next launch", () => {
    // The fourth state, and the one a real window found rather than a test imagined. The revoke
    // writes the withdrawal; until the assistant restarts, this process is still offering the tool
    // and letting calls through on the lists it started with. Drawn as `in-effect` with a lone
    // **revoke** — which is what the first version did — the row reports nothing about the click
    // that had just changed the file, and leaves no control that ends the wait or undoes it.
    const html = renderTools(
      [toolRow({ tool: "browser_evaluate", effect: "code-execution" })],
      true,
      {
        registerRow: settingRow("mcp.register_tools", ["playwright:browser_evaluate"], []),
        allowRow: settingRow("permissions.allow", ["playwright_browser_evaluate"], []),
      },
    );
    expect(html).toContain('data-grant="withdrawn"');
    expect(html).toContain("this process runs the lists it started with");
    expect(html).toContain("restart now");
    expect(html).toContain("put it back");
    expect(html).not.toContain(">revoke<");
    expect(html).toContain("already out of the saved lists");
    expect(untippedControls(html)).toEqual([]);
  });

  it("reads the grant from the two settings rows, and calls a half-written pair not granted", () => {
    // The state is read from the settings frame rather than from what this page last clicked, because
    // a second window, a restart, or a hand edit all move the file and none of them tell this panel.
    // One name in one list is a pair that is not a pair: the registry needs the qualified name and the
    // permission rules need the model-facing one, so the honest reading is "still refused" — and the
    // button then offers both, which finishes what the file started.
    const html = renderTools(
      [gatedRow("browser_evaluate")],
      true,
      {
        registerRow: settingRow("mcp.register_tools", [], ["playwright:browser_evaluate"]),
        allowRow: settingRow("permissions.allow", []),
      },
    );
    expect(html).toContain('data-grant="none"');
    expect(html).toContain(">allow<");
  });

  it("greys the grant control out when this build sent no settings rows to stage a grant into", () => {
    // No row means no settings service behind this build, and a control that would be refused before
    // it wrote anything is worse than a control that is not there. The bubble says which case it is.
    const html = renderTools([gatedRow()], true, { registerRow: null, allowRow: null });
    expect(html).toContain("disabled");
    expect(html).toContain("no settings file here to stage");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says a saved permission waits for the assistant to restart, not for the tool servers", () => {
    // The third sentence `applied` can earn (ADR-108). The second one — about a definition the tool
    // servers pick up when they next start — is false of a permission, because the two lists a grant
    // writes are read once, when this process builds its tool registry.
    const html = render({ notice: notice({ applied: "grant" }) });
    expect(html).toContain("the assistant has to restart before that change is in force");
    const definition = render({ notice: notice({ applied: "restart" }) });
    expect(definition).toContain("the next time the tool servers start");
  });

  it("draws a tier picker on every tool row for a build that can stage classifications (ADR-157)", () => {
    const html = renderTools([refusedRow()], true, {
      ...grantRows(null, null),
      canClassify: true,
      classifyRow: classifyRow({}),
    });
    expect(html).toContain('class="tool-tier"');
    expect(html).toContain('data-tier="none"');
    // No staged line, so no staged sentence — and no withdrawn one either. (Both are matched by
    // their own openings, because the picker's bubble discusses classification in prose and no
    // substring as loose as "classified " is unique to a row state.)
    expect(html).not.toContain("classified read-only in this app");
    expect(html).not.toContain("comes out of the table");
    // The refusal line beside the row moved with the control: it used to send the person to a
    // file, which is the chore this picker replaces. (The switch's *bubble* keeps the file
    // sentence for a build without the picker; this asserts the line the person reads first.)
    expect(html).toContain("not classified — pick what it does in the tier picker on this row");
    expect(untippedControls(html)).toEqual([]);
  });

  it("draws no picker for a build that cannot write the table, and leaves the file sentence standing", () => {
    // The capability and the settings row are both gates: a picker that can only ever produce
    // "this build has no settings service" is the fake control this panel's history keeps removing,
    // and with no picker the old sentence must keep pointing where the verdict can still go —
    // config.toml, by hand — rather than at a dropdown that is not on screen.
    const noCapability = renderTools([refusedRow()], true, {
      ...grantRows(null, null),
      canClassify: false,
      classifyRow: classifyRow({}),
    });
    expect(noCapability).not.toContain('class="tool-tier"');
    expect(noCapability).toContain("add it to [mcp].classify");
    const noRow = renderTools([refusedRow()], true, {
      ...grantRows(null, null),
      canClassify: true,
      classifyRow: null,
    });
    expect(noRow).not.toContain('class="tool-tier"');
  });

  it("offers the five tiers and the unset floor, and nothing else", () => {
    const html = renderTools([refusedRow()], true, {
      ...grantRows(null, null),
      canClassify: true,
      classifyRow: classifyRow({}),
    });
    for (const tier of [
      "read-only",
      "reversible-write",
      "destructive",
      "code-execution",
      "unclassified",
    ]) {
      expect(html).toContain(`<option value="${tier}">${tier}</option>`);
    }
    // RenderToStaticMarkup puts `selected=""` on the option the value chooses, and here the value
    // chooses unset — which is this test's own claim in a second form: with no line written, the
    // floor is what the select already says.
    expect(html).toMatch(/<option value=""[^>]*\sselected(?:="")?>unset — no line from this app<\/option>/);
    // Six options on one row and one row: a seventh spelling would be a tier no gate in
    // `permissions/policy.py` reads, and the backend's Literal would refuse it on the wire anyway.
    expect(html.match(/<option/g)?.length).toBe(6);
  });

  it("shows the staged tier on the select and keeps this process's refusal in words", () => {
    const html = renderTools([refusedRow()], true, {
      ...grantRows(null, null),
      canClassify: true,
      classifyRow: classifyRow({}, { "playwright:mystery_tool": "read-only" }),
    });
    expect(html).toContain('data-tier="staged"');
    // The select marks the staged tier selected, not the shipped verdict the row still shows —
    // what the person is looking at is the table the next launch will build (ADR-151's posture).
    const selected = [...html.matchAll(/<option value="([a-z-]+)"[^>]*\sselected(?:="")?>/g)].map(
      (m) => m[1],
    );
    expect(selected).toEqual(["read-only"]);
    expect(html).toContain("classified read-only in this app&#x27;s settings file");
    expect(html).toContain("this process still refuses it until the assistant restarts");
    // And the wall has not moved: the row is still listed as refused.
    expect(html).toContain('data-offered="false"');
  });

  it("marks a line already running, and names the take-back from this process's side", () => {
    const running = toolRow({ tool: "task_list", effect: "read-only", offered: true, reason: "" });
    const saved = renderTools([running], true, {
      ...grantRows(null, null),
      canClassify: true,
      classifyRow: classifyRow({ "playwright:task_list": "read-only" }),
    });
    expect(saved).toContain('data-tier="saved"');
    expect(saved).not.toContain("classified read-only in this app");
    expect(saved).not.toContain("comes out of the table");
    // The take-back: this app's own table has run with a line for this tool, and the staged copy
    // no longer holds it. The row says what the next launch will do and what this one still does.
    const withdrawn = renderTools([running], true, {
      ...grantRows(null, null),
      canClassify: true,
      classifyRow: classifyRow({ "playwright:task_list": "read-only" }, {}),
    });
    expect(withdrawn).toContain('data-tier="withdrawn"');
    expect(withdrawn).toContain("that line comes out of the table at the next launch");
    expect(withdrawn).toContain("this process still runs it as read-only");
  });

  it("describes every control it draws, in every state it can be in", () => {
    for (const over of [
      {},
      { panel: null },
      { online: false },
      { canAdd: false },
      {
        panel: surface({
          tools: [
            toolRow(),
            toolRow({
              tool: "browser_run_code_unsafe",
              effect: "code-execution",
              offered: false,
              reason: "code-execution",
            }),
          ],
        }),
      },
      {
        panel: surface({
          servers: [
            server(),
            server({ name: "github", editable: false, source: "claude-user", enabled: false }),
            server({ name: "broken", connected: false, tools: 0, problem: "exited straight away" }),
          ],
          problems: ["one definition in the file could not be read"],
        }),
        notice: notice(),
      },
      {
        panel: surface({
          servers: [server({ name: "filesystem" })],
          dismissed: ["playwright", "desktop-commander"],
        }),
      },
      { catalog: catalog() },
      { catalog: catalog({ hits: [], error: "timeout", detail: "TimeoutException" }) },
      {
        catalog: catalog({
          hits: [
            catalogHit({
              registry_type: "oci",
              command: "",
              args: [],
              name_taken: true,
              status: "deprecated",
              problem:
                "this build has no runner for a package of type oci, so the command line has to be written by hand",
            }),
          ],
        }),
      },
      { catalog: catalog({ hits: [remoteHit()] }) },
      { catalog: catalog({ hits: [bundleHit()] }) },
      { catalog: catalog({ hits: [bundleHit()] }), canBundles: false },
      { searching: true },
      { canSearch: false },
      { canBundles: false },
    ]) {
      expect(untippedControls(render(over))).toEqual([]);
    }
  });
});

describe("the registry search in the tool-server panel", () => {
  it("draws the box only for a build that can both ask and write", () => {
    // Two capabilities, and both are needed: a lookup with no definitions file has nowhere to hand
    // the answer, and a form with no lookup has no box. Either half alone would be a control that
    // answers nothing.
    const both = render({ canAdd: true, canSearch: true });
    expect(both).toContain('class="registry-search"');
    expect(both).toContain("find a server in the public registry");
    expect(render({ canAdd: false, canSearch: true })).not.toContain("registry-search");
    expect(render({ canAdd: true, canSearch: false })).not.toContain("registry-search");
  });

  it("caps the box at the length the command allows, because a longer one is dropped in silence", () => {
    // `parse_command` returns None for a payload that fails validation, so a 201-character search
    // never reaches the dispatcher and no frame ever comes back. The page is the only half that can
    // stop it, and the only way to test that half without a browser is the attribute it sets.
    expect(render()).toContain('maxLength="200"');
  });

  it("prints the four counts the backend measured rather than one result number", () => {
    // The registry returns every version of every match, and a large share of what it lists is not a
    // program this build would start. "12 entries · 4 servers · 2 this build can neither start nor
    // dial · 1 shown" is the sentence a person can act on; "12 results" describes neither the
    // servers nor the ones they can run. What the third number counts moved on 2026-11-01 (ADR-133):
    // a remote endpoint became a server this build can connect to, so the label says both verbs.
    const html = render({ catalog: catalog() });
    expect(html).toContain("12 entries");
    expect(html).toContain("4 servers");
    expect(html).toContain("2 this build can neither start nor dial");
    expect(html).toContain("1 shown");
  });

  it("names the servers the cap cut, instead of letting the counts stop adding up", () => {
    // Found by running `scripts/registry-probe.py` on 2026-11-01, not invented: a `github` search
    // answered 27 servers, 0 left out, 12 shown — 15 servers counted nowhere. The identity the
    // sentence implied had held only because the cap never used to bite: before ADR-133 most servers
    // were dropped for carrying no package, so what survived sat well under 12.
    const html = render({ catalog: catalog({ distinct: 27, dropped: 0, shown: 12, capped: 15 }) });
    expect(html).toContain("27 servers");
    expect(html).toContain("12 shown");
    expect(html).toContain("15 more it would have shown, past the 12 this list stops at");
    // And the clause stays out of the way when nothing was cut, rather than printing a zero.
    expect(render({ catalog: catalog() })).not.toContain("this list stops at");
  });

  it("offers the same chip on a remote hit, and prints the address it would fill", () => {
    // The limitation the author asked to remove. A registry entry with no package used to be dropped
    // before it reached this page, so there was nothing here to offer. It is a row now, with the
    // address printed where a command line would be and the same `use this` beside it — because the
    // backend can dial what that click fills.
    const html = render({ catalog: catalog({ hits: [remoteHit()] }) });
    expect(html).toContain("ac.inference.sh/mcp");
    expect(html).toContain("https://sh.inference.ac");
    expect(html).toContain("use this");
    // And the one thing the registry cannot supply for an endpoint: the header it wants.
    expect(html).toContain("only you can fill this in:");
    expect(untippedControls(html)).toEqual([]);
  });

  it("draws two add sections, each named for what it does with a server", () => {
    // The author's own words for the two headings. Two sections and not one wider form, because the
    // backend refuses a remote row that carries a command and a local row that carries a url: the
    // obvious state a single form would let someone type is the state that can only end in a refusal.
    const html = render();
    expect(html).toContain("<h3>add a local server</h3>");
    expect(html).toContain("<h3>add a streamable-http server</h3>");
    expect(html).not.toContain("<h3>add a server</h3>");
    expect(html).toContain('id="mcp_remote_url"');
    expect(html).toContain("https, or http only for a server on this machine");
    // The gap the second form cannot close, said on the button that opens it rather than left for
    // the first refusal to mention: an address has no release to pin.
    expect(html).toContain("an address has no release to pin");
    expect(untippedControls(html)).toEqual([]);
  });

  it("greys the remote add while its name or its address box is still empty", () => {
    // The default draft is empty, so the second form's submit renders disabled. What is *not*
    // checked here — and deliberately not checked anywhere in this file — is the address itself:
    // the page never parses a url, because the rule that refuses a cleartext address or a credential
    // inside one has to be the same rule that refuses a hand-written definitions file, and a second
    // copy of it here could only disagree with the first.
    const html = render();
    const remote = html.slice(html.indexOf("add a streamable-http server"));
    expect(remote).toContain("<button type=\"submit\" disabled");
  });

  it("hands a hit to the form, and says that is all it did", () => {
    const html = render({ catalog: catalog() });
    // The command line this build derived, printed in full so it can be read before it is used.
    expect(html).toContain("npx -y @2kw/mcp-server@1.4.2");
    expect(html).toContain("use this");
    // And the sentence that keeps this from reading as an install — with the second verb the second
    // transport added (ADR-133), because "connects to nothing" is a promise a stdio-only build
    // never had to make.
    expect(html).toContain(
      "Searching downloads nothing, starts nothing, connects to nothing and writes nothing",
    );
  });

  it("names the publisher, because that is the only provenance a registry entry carries", () => {
    const html = render({ catalog: catalog() });
    expect(html).toContain("io.github.2kw.mcp-server");
    expect(html).toContain("https://github.com/2kw/mcp-server");
  });

  it("names the variables a package asks for, and never a value for any of them", () => {
    // The registry's own `default` is the publisher's suggestion and is shown as that. Nothing here
    // is written into the draft: an environment value is the one field in this path that reaches a
    // process with power.
    const html = render({ catalog: catalog() });
    expect(html).toContain("GITHUB_TOKEN");
    expect(html).toContain("(required)");
    expect(html).toContain("only you can fill this in: GITHUB_TOKEN");
    const suggested = render({
      catalog: catalog({ hits: [catalogHit({ env: [catalogEnv({ default: "https://mom.achromat.ai" })] })] }),
    });
    expect(suggested).toContain("the publisher suggests https://mom.achromat.ai");
  });

  it("offers no use control for a hit with nothing to fill, and says why in its words", () => {
    // An `oci` image is kept — the person can write the docker line — but there is no command line
    // and no address here to prefill, so the row prints the image reference and the backend's own
    // refusal sentence instead of a button that would fill a form with an empty command. Since
    // ADR-133 the chip is offered on an address as readily as on a command line; what it has never
    // been offered on is a hit that carries neither.
    const html = render({
      catalog: catalog({
        hits: [
          catalogHit({
            registry_name: "ai.aliengiraffe.spotdb",
            registry_type: "oci",
            identifier: "docker.io/aliengiraffe/spotdb:0.1.0",
            command: "",
            args: [],
            problem:
              "this build has no runner for a package of type oci, so the command line has to be written by hand",
          }),
        ],
      }),
    });
    // The control, not the phrase: `>use this<` is the button's text node. A bare "use this"
    // check tripped once during ADR-154 on the sequence inside "because this…" in a new bubble's
    // prose — the prose has since been reworded, but the anchor stays because it asks the
    // question this test actually asks, and it is the same anchor `>install bundle<` uses.
    expect(html).not.toContain(">use this<");
    expect(html).toContain("docker.io/aliengiraffe/spotdb:0.1.0");
    expect(html).toContain("no runner for a package of type oci");
  });

  it("offers install bundle instead of use this on an mcpb hit (ADR-154)", () => {
    // A bundle hit has no command line and no address to prefill, so the `use this` block above
    // never draws on it; what it gets is the chip the backend's own problem sentence points at.
    // The chip's payload is the hit's own pair — the https url and the registry's digest — which
    // vitest cannot click (this suite renders to markup), but the chip carrying the hit is pinned
    // here and what the click sends is pinned by the real window in `webview-probe.mjs`.
    const html = render({ catalog: catalog({ hits: [bundleHit()] }) });
    expect(html).toContain(">install bundle<");
    expect(html).not.toContain(">use this<");
    // The backend's sentence, riding through unchanged, ending where the chip is. The chip's own
    // bubble is pinned by the panel's tip audit (every control, a sentence); its id hashes the
    // registry name, so no literal id belongs in this assertion.
    expect(html).toContain("press install bundle");
  });

  it("draws no install control on an mcpb hit when this build cannot install bundles (ADR-154)", () => {
    // A build with no bundle directory and nowhere to record the row must not render a control
    // that installs code and writes nothing down — and must not pretend the hit is ordinary
    // either: with no chip it shows the backend's sentence and nothing else.
    const html = render({ canBundles: false, catalog: catalog({ hits: [bundleHit()] }) });
    expect(html).not.toContain(">install bundle<");
    expect(html).not.toContain('aria-label="install a bundle from a file"');
    expect(html).not.toContain('accept=".mcpb"');
    expect(html).toContain("press install bundle");
  });

  it("draws the bundle picker only for a build that can answer it (ADR-154)", () => {
    // `install from file…` rides on `mcp.bundles` alone — the search capability is not its gate,
    // because a bundle the person downloaded themselves reaches this control as easily as one the
    // registry points at.
    const withBundles = render({ canSearch: false });
    expect(withBundles).toContain('aria-label="install a bundle from a file"');
    expect(withBundles).toContain(">install from file…<");
    expect(withBundles).toContain('accept=".mcpb"');
    const without = render({ canBundles: false });
    expect(without).not.toContain('aria-label="install a bundle from a file"');
    expect(without).not.toContain('accept=".mcpb"');
  });

  it("says a deprecated server is deprecated instead of hiding it", () => {
    const html = render({ catalog: catalog({ hits: [catalogHit({ status: "deprecated" })] }) });
    expect(html).toContain("deprecated");
    expect(html).toContain('data-deprecated="true"');
  });

  it("says when the name it would use is already taken on this machine", () => {
    // A fact about this machine, not about the registry: the store refuses a name it already has, so
    // the row has to say so before the add rather than let the refusal arrive as a surprise.
    const html = render({ catalog: catalog({ hits: [catalogHit({ name_taken: true })] }) });
    expect(html).toContain("is already used by a server on this machine");
    expect(html).toContain('data-taken="true"');
  });

  it("separates “nothing matched” from “the registry did not answer”", () => {
    // Both are an empty list, and they are different things to act on: one is a shorter phrase, the
    // other is a service that was measured taking 25 seconds and once not answering at all.
    const empty = render({ catalog: catalog({ hits: [], seen: 0, distinct: 0, dropped: 0, shown: 0 }) });
    expect(empty).toContain("Nothing in the registry matched");
    expect(empty).not.toContain("did not answer");
    const slow = render({ catalog: catalog({ hits: [], error: "timeout", detail: "TimeoutException" }) });
    expect(slow).toContain("did not answer within 60 seconds");
    expect(slow).toContain("TimeoutException");
    expect(slow).not.toContain("Nothing in the registry matched");
  });

  it("says the wait it actually gives itself, in both places it is promised", () => {
    // The number belongs to the backend (`SEARCH_TIMEOUT_S`), and three sentences in this file quote
    // it by hand. A test here cannot read a Python constant, so what it can do is make the sentences a
    // claim under test: raising the budget then has to edit a test as well as the copy, which is the
    // tripwire that keeps "stops asking after N seconds" from drifting away from what the build does.
    // Measured the evening the budget doubled: four phrases answered at 15.3, 16.6, 44.1 and 45.6 s.
    const html = render({ searching: true });
    expect(html).toContain("this build stops asking after 60 seconds");
    expect(html).toContain("This build stops asking after 60 seconds");
    expect(html).not.toContain("stops asking after 30 seconds");
  });

  it("says what an added server does not offer, which is the part the word “install” hides", () => {
    // The answer the person asked for: installed and connected, and no tool offered until each name
    // is classified. Printed under the results rather than only inside a bubble.
    const html = render({ catalog: catalog() });
    expect(html).toContain("not classified");
    expect(html).toContain("[mcp].classify");
    expect(html).toContain("nothing the model may ask for, until you say otherwise");
  });

  it("says how old the answer is and when this page got it", () => {
    // The frame's own `age_s` is the backend's cache, not this window's patience: a result fetched
    // before lunch is not "asked just now", so the receipt time rides along and is printed.
    const fresh = render({ catalog: catalog() });
    expect(fresh).toContain("asked the registry just now");
    expect(fresh).toContain("3400 ms");
    const cached = render({ catalog: catalog({ age_s: 120.4 }) });
    expect(cached).toContain("answered from an answer 120 s old");
  });

  it("says it is searching, and stops offering a second search while it is", () => {
    // The measured service answered a real search in 3.2-25 s and never answered one at all, and it
    // sends no cache or rate-limit headers: every press is another request to someone else's
    // preview deployment.
    const searching = render({ searching: true });
    expect(searching).toContain("searching…");
    expect(searching).toContain("asking the registry…");
    // The box itself goes dead while a lookup is in flight. The button is dead in every static
    // render here — a string render cannot type a phrase into it — so the input is the control that
    // can tell the two states apart.
    expect(searching).toMatch(/<input[^>]*aria-label="search the MCP registry"[^>]*disabled/);
    expect(render()).not.toMatch(/<input[^>]*aria-label="search the MCP registry"[^>]*disabled/);
  });
});

// ── the update control (ADR-088) ─────────────────────────────────────────────
//
// The control asks one question of a package index and may change one version. What it must never do
// is offer itself on a row this build would refuse, describe an act the backend will not perform, or
// leave a person guessing which of five outcomes just happened.

/** The one button this section is about, found by the bubble that describes it. */
function updateButton(html: string, name = "playwright"): string {
  const match = html.match(
    new RegExp(`<button[^>]*aria-describedby="tip_mcp_${name}_update"[^>]*>[\\s\\S]*?</button>`),
  );
  return match === null ? "" : match[0];
}

describe("installing an MCP Bundle in the tool-server panel", () => {
  it("offers install bundle on an mcpb hit that names a download, and on no other hit", () => {
    // The two halves of the gate are the backend's: the registry only fills `bundle_url` for an
    // `mcpb` entry whose file url is https (a fetcher that could answer to it), and only a build
    // with `mcp.bundles` — a bundle directory *and* a definitions file — can turn those bytes into
    // a row rather than code on disk with nothing to run them. A chip that cannot answer is worse
    // than no chip, so each missing half takes it away.
    const html = render({ catalog: catalog({ hits: [bundleHit()] }) });
    expect(html).toContain(">install bundle<");
    // What the row prints instead of a command line is the backend's own sentence, ending where
    // this panel's chip begins — the two are written to point at each other.
    expect(html).toContain("there is no command line to prefill");
    expect(html).toContain("press install bundle");
    // A non-mcpb hit carries no download, whatever the capability says.
    expect(render({ catalog: catalog() })).not.toContain(">install bundle<");
    // And an `mcpb` entry whose registry names no https file stays the hand-type row it was before
    // ADR-154, with the other backend sentence to say why there is nothing to press.
    const noUrl = render({
      catalog: catalog({
        hits: [
          bundleHit({
            bundle_url: "",
            bundle_sha256: "",
            problem:
              "this is an MCP Bundle (.mcpb) file, but the registry names no https file URL for " +
              "it, and this build fetches bundles over https only",
          }),
        ],
      }),
    });
    expect(noUrl).not.toContain(">install bundle<");
    expect(noUrl).toContain("names no https file URL");
  });

  it("draws the chip for a build that can install and no chip for one that cannot", () => {
    // The capability is a third question, answered separately from `mcp` and `mcp.registry`: the
    // first says this process has a definitions file, the second says it wired in the lookup, and
    // this one says a bundle can land — both a directory to unpack into and a file to record the
    // row in. A build without it gets the row, the backend's sentence and no control: the row is
    // the search answer, and the missing control is the capability speaking.
    expect(render({ catalog: catalog({ hits: [bundleHit()] }), canBundles: false })).not.toContain(
      ">install bundle<",
    );
    expect(render({ catalog: catalog({ hits: [bundleHit()] }), canBundles: false })).toContain(
      "this is an MCP Bundle (.mcpb) file",
    );
  });

  it("sends the hit's own download and published digest, unchanged, as one command", () => {
    // The click is what a static render cannot fire, so the call site is the claim — pinned in the
    // source the way the composition guard is. What has to be pinned is the *pair*: the url and the
    // digest leave the window exactly as the registry's answer carried them, because the backend
    // compares that digest against the bytes before a byte of them is unpacked, and a panel that
    // re-derived either half would be installing something other than what it showed.
    expect(mcpPanelSource).toContain(
      "onInstallBundle({ url: hit.bundle_url, sha256: hit.bundle_sha256 })",
    );
  });

  it("offers install from file on the capability alone, and filters the picker to one extension", () => {
    // Deliberately *not* gated on the search box's two capabilities: the backend sends
    // `mcp.bundles` without `mcp.registry` precisely because a bundle the person already has
    // answers just as well as one the registry points at, and hiding this control on a build with
    // no search would hide a control that answers fine. It filters where the composer's picker
    // deliberately does not: this control can act on exactly one kind of file, and offering the
    // rest is offering a refusal.
    const html = render({ canSearch: false });
    expect(html).toContain("install from file…");
    expect(html).toContain('accept=".mcpb"');
    expect(render({ canBundles: false })).not.toContain("install from file");
    expect(render({ canBundles: false })).not.toContain('accept=".mcpb"');
  });

  it("sends the chosen file's path, sends nothing on a cancel, and sends nothing on a nameless pick", () => {
    // Three branches of the picker's one handler, pinned at the source because no static render
    // can open a picker and this suite has no jsdom — the same route every platform seam here is
    // measured. A file *with* a location sends the one-source command. A cancelled picker reports
    // no file at all: that is not an error, and it sends nothing. And a file this window can see
    // but cannot locate — the case its own webview actually produces — is refused here rather than
    // sent as a bare name: the backend opens paths from *its* working directory, so a name alone
    // is a wrong-file install dressed up as a path. The panel's sentence says so instead.
    expect(mcpPanelSource).toContain("onInstallBundle({ path })");
    expect(mcpPanelSource).toContain("if (chosen === undefined) return;");
    expect(mcpPanelSource).toContain("setBundleProblem(BUNDLE_NO_PATH_TEXT);");
    // And the picker's bubble, always in the markup, carries the honesty about what this window's
    // picker can learn — the sentence a person needs before the press, not after the refusal.
    expect(render()).toContain("its name, its size and its bytes");
    expect(render({ canBundles: false })).not.toContain("its name, its size and its bytes");
  });
});

describe("the update control on a tool-server row", () => {
  it("is offered on the rows this build can update, and on no others", () => {
    const owned = render();
    expect(updateButton(owned)).toContain(">update<");

    // A row whose command is an executable path has no release to name — the path is its pin — and a
    // row found in another tool's configuration is updated in that file. The backend says which rows
    // these are (`updatable`), and the panel does not guess from `editable`: the browser row is not
    // editable and *is* updatable, which is exactly the pair a guess would get wrong.
    const path = render({ panel: surface({ servers: [server({ updatable: false })] }) });
    expect(updateButton(path)).toBe("");
    expect(path).toContain(">remove<");

    const foreign = render({
      panel: surface({
        servers: [server({ name: "filesystem", source: "claude-user", editable: false, updatable: false })],
      }),
    });
    expect(updateButton(foreign, "filesystem")).toBe("");
    expect(foreign).toContain("copy to mine");

    // …and the built-in browser row gets it, though nothing about it is editable. Its remove stays
    // too, and means something else: there is no definition to delete, so the row is dismissed
    // (ADR-081). An update and a dismissal are different acts on the same row.
    const browser = render({
      panel: surface({
        servers: [server({ source: "browser", editable: false, updatable: true, package: "" })],
      }),
    });
    expect(updateButton(browser)).toContain(">update<");
    expect(browser).toContain(">remove<");
    expect(browser).toContain("no definition to delete here");
    expect(untippedControls(owned)).toEqual([]);
    expect(untippedControls(path)).toEqual([]);
    expect(untippedControls(foreign)).toEqual([]);
    expect(untippedControls(browser)).toEqual([]);
  });

  it("says what it will do, in the words that fit the row it sits on", () => {
    // Two different acts wear the word "update": a version tag in this app's own file, and a package
    // installer run against a directory on this machine. One sentence true of both would be false of
    // one of them.
    // (The spans quoted here avoid the apostrophes, which the markup escapes as `&#x27;`.)
    const owned = render();
    expect(owned).toContain("written into this definition in this app");
    expect(owned).toContain("classified again from scratch");
    expect(owned).toContain("Nothing is fetched until this is pressed");

    const browser = render({
      panel: surface({
        servers: [server({ source: "browser", editable: false, updatable: true, package: "" })],
      }),
    });
    expect(browser).toContain("installs them into the node_modules tree this row");
    expect(browser).toContain("told to take exactly those versions and to run none of the fetched");
    expect(browser).toContain("a bundle is updated by rebuilding it");
    expect(browser).not.toContain("written into this definition in this app");
  });

  it("prints the answer on the row it describes, and on no other row", () => {
    const html = render({ update: update() });
    expect(html).toContain('<p class="server-update" data-outcome="updated">');
    expect(html).toContain("installed @playwright/mcp 0.0.83 → 0.0.84");
    expect(html).toContain("asked ");

    // A receipt for a row that is not on screen is not painted anywhere. It cannot be attached to a
    // row that was never asked about, and drawing it at the top of the panel would read as a verdict
    // on the whole list.
    const elsewhere = render({
      panel: surface({ servers: [server({ name: "filesystem" })] }),
      update: update(),
    });
    expect(elsewhere).not.toContain("server-update");
    expect(untippedControls(html)).toEqual([]);
    expect(untippedControls(elsewhere)).toEqual([]);
  });

  it("gives each of the five outcomes a heading, and keeps the backend's sentence whole", () => {
    // The five words are the shared vocabulary — `mcp/update.py::OUTCOMES`, and the same union in
    // `protocol.ts`. The sentence after the heading is written where the decision was made, so the
    // panel's job is the heading and nothing else.
    const headings = [
      ["updated", "updated"],
      ["current", "already newest"],
      ["unchanged", "left as it was"],
      ["refused", "not updated"],
      ["unavailable", "could not check"],
    ] as const;
    for (const [outcome, heading] of headings) {
      const html = render({ update: update({ outcome, detail: `sentence for ${outcome}` }) });
      expect(html).toContain(`data-outcome="${outcome}">`);
      expect(html).toContain(`<b>${heading}</b>`);
      expect(html).toContain(`sentence for ${outcome}`);
      expect(untippedControls(html)).toEqual([]);
    }
    // A sixth word cannot be written here at all — the union in `protocol.ts` is the same five, and
    // the backend's own `_result` raises before a frame could carry one. The cast is how the panel's
    // fallback is reached: an outcome it has no heading for is printed as it arrived rather than
    // quietly turned into one of the five, so a drift between the two languages shows up as a word
    // nobody recognises instead of as a wrong sentence.
    const unknown = render({ update: update({ outcome: "reverted" as McpUpdate["outcome"] }) });
    expect(unknown).toContain("<b>reverted</b>");
  });

  it("works on one row at a time, and says which one", () => {
    const two = surface({ servers: [server(), server({ name: "filesystem" })] });

    const busy = render({ panel: two, updating: "playwright" });
    expect(updateButton(busy)).toContain("checking…");
    expect(updateButton(busy)).toContain('data-busy="true"');
    expect(updateButton(busy)).toContain("disabled");

    // Another row's lookup does not make this row look busy — it does make this row's control dead,
    // because the backend queues these against each other and a press that only waits behind another
    // one is a press that was offered and then ignored.
    const other = render({ panel: two, updating: "filesystem" });
    expect(updateButton(other)).toContain(">update<");
    expect(updateButton(other)).not.toContain('data-busy="true"');
    expect(updateButton(other)).toContain("disabled");
    // The row that is working says so, in its own label.
    expect(updateButton(other, "filesystem")).toContain("checking…");

    const idle = render({ panel: two });
    expect(updateButton(idle)).toContain(">update<");
    expect(updateButton(idle)).not.toContain("disabled");
    expect(untippedControls(busy)).toEqual([]);
    expect(untippedControls(other)).toEqual([]);
  });

  it("lets the answer be cleared without undoing what it reports", () => {
    const html = render({ update: update({ outcome: "current" }) });
    expect(html).toContain("mcp_playwright_update_dismiss");
    expect(html).toContain(">dismiss<");
    expect(html).toContain("a row that was already newest is still newest");
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });
});

// ──────────────────────────────────────────────────────────────────────────────────────
// The two rate boxes on a tool-server row (ADR-091).
//
// A server that answers is not a server that is welcome: the shipped search entry reaches a search
// engine through a headless browser, and asking it too fast is answered with a bot check rather than
// with an error this build could handle. What belongs to the panel is which rows get the boxes, where
// they sit, what they are prefilled with, and what they say about a number the store will not take.
// What a number does to a call that is already queued is `backend/tests/test_mcp_limits.py`; typing
// into one and reading the repaint back is measured in the real window by `scripts/webview-probe.mjs`
// for the same reason the armed two-step removal is — a static render cannot type.
// ──────────────────────────────────────────────────────────────────────────────────────

/** One box, found by the accessible name the panel gives it rather than by a class. */
function limitBox(html: string, label: string): string {
  const match = html.match(new RegExp(`<input[^>]*aria-label="${label}"[^>]*>`));
  return match === null ? "" : match[0];
}

describe("the rate limits on a tool-server row", () => {
  it("draws both boxes to the right of remove, on the rows this app wrote", () => {
    const html = render();
    const remove = html.indexOf(">remove<");
    const cap = html.indexOf('aria-label="calls at a time for playwright"');
    const gap = html.indexOf('aria-label="seconds between calls for playwright"');
    expect(remove).toBeGreaterThan(-1);
    // The order is the request: the boxes sit after the removal, in the same action group, so the
    // row reads as one line of controls rather than as a form.
    expect(cap).toBeGreaterThan(remove);
    expect(gap).toBeGreaterThan(cap);
    expect(html).toContain('<span class="server-limits">');
    // The unit is spelled out beside the box rather than hidden in a placeholder, because a
    // placeholder disappears the moment a number is typed and the unit is the part that changes.
    expect(html).toContain(">at a time<");
    expect(html).toContain(">s apart<");
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });

  it("prefills each box with the numbers the row carries, in the unit that box is in", () => {
    const html = render({
      panel: surface({
        servers: [
          server({ name: "metered", max_concurrent: 1, min_gap_ms: 1500 }),
        ],
      }),
    });
    expect(limitBox(html, "calls at a time for metered")).toContain('value="1"');
    // Milliseconds on the wire, seconds in the box: 1500 is drawn as 1.5. A box that showed 1500
    // next to the words "s apart" would be a box that lies about its own unit.
    expect(limitBox(html, "seconds between calls for metered")).toContain('value="1.5"');
    expect(untippedControls(html)).toEqual([]);
  });

  it("draws neither box on a row this app has no file entry for", () => {
    // The backend refuses to write a number for these (ADR-022), so a box here would be a control
    // that answers nothing — the failure mode every other refusal in this panel exists to avoid.
    const foreign = render({
      panel: surface({
        servers: [
          server({ name: "filesystem", source: "claude-user", editable: false, updatable: false }),
        ],
      }),
    });
    expect(limitBox(foreign, "calls at a time for filesystem")).toBe("");
    expect(limitBox(foreign, "seconds between calls for filesystem")).toBe("");
    expect(foreign).not.toContain("server-limits");
    expect(untippedControls(foreign)).toEqual([]);

    // The built-in browser row is the half a guess gets wrong: this build assembled that command line
    // itself, and still has no definition of its own to write a rate into.
    const browser = render({
      panel: surface({
        servers: [server({ source: "browser", editable: false, updatable: true, package: "" })],
      }),
    });
    expect(browser).toContain(">remove<");
    expect(browser).not.toContain("server-limits");
    expect(untippedControls(browser)).toEqual([]);
  });

  it("says what each box means, and that an empty one is not a limit", () => {
    const html = render();
    expect(html).toContain("How many of this server");
    expect(html).toContain("0 — or an empty box — means no cap");
    expect(html).toContain("in seconds: 1.5 means");
    expect(html).toContain("makes it answer with a bot check instead of results");
    expect(untippedControls(html)).toEqual([]);
  });

  it("mirrors the store's bounds on the inputs, as a hint and not as a second authority", () => {
    const html = render();
    const cap = limitBox(html, "calls at a time for playwright");
    expect(cap).toContain('type="number"');
    expect(cap).toContain('min="0"');
    expect(cap).toContain('max="16"');
    const gap = limitBox(html, "seconds between calls for playwright");
    expect(gap).toContain('max="600"');
    // A tenth of a second is the smallest spacing worth asking for, and the store keeps it as an
    // integer number of milliseconds — 100 ms, not a fraction of one.
    expect(gap).toContain('step="0.1"');
    expect(untippedControls(html)).toEqual([]);
  });

  it("will not take a number from a window that is not talking to the backend", () => {
    const offline = render({ online: false });
    expect(limitBox(offline, "calls at a time for playwright")).toContain("disabled");
    expect(limitBox(offline, "seconds between calls for playwright")).toContain("disabled");
    expect(untippedControls(offline)).toEqual([]);
  });
});

/**
 * The "Head" switch (ADR-092, as ADR-110 widened it).
 *
 * What a click sends is measured in the real window by `scripts/webview-probe.mjs`, like the armed
 * removal; what is claimed here is that **every** row grows the switch, which way an untouched row
 * reads, and what the panel says beside each kind.
 */
function headButton(html: string): string {
  const match = html.match(/<button[^>]*class="head-toggle"[^>]*>/);
  return match === null ? "" : match[0];
}

function headButtons(html: string): string[] {
  return html.match(/<button[^>]*class="head-toggle"[^>]*>/g) ?? [];
}

describe("the head switch on a tool-server row", () => {
  it("draws Head to the right of the enable switch, off on a row nobody has granted", () => {
    const html = render();
    const turn = html.indexOf(">turn off<");
    const head = html.indexOf(">Head<");
    expect(turn).toBeGreaterThan(-1);
    // "at the right of the turn off button" is the request, and the order in the markup is what
    // puts it there — the action group lays its children out left to right.
    expect(head).toBeGreaterThan(turn);
    expect(headButton(html)).toContain('data-on="false"');
    expect(headButton(html)).toContain('aria-pressed="false"');
    // The default row is named playwright and still gets the switch: the panel does not guess an
    // exemption from a name, it reads the flag the backend sent — the same flag that says whether
    // the registry holds that row exempt, which is a fact about the server, not its spelling.
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });

  it("shows the switch pressed, in its own words, when the row has been granted", () => {
    const html = render({
      panel: surface({ servers: [server({ name: "metered", head_allowed: true })] }),
    });
    expect(headButton(html)).toContain('data-on="true"');
    expect(headButton(html)).toContain('aria-pressed="true"');
    expect(html).toContain("Allows metered to act while the head/headless chip is on");
    expect(untippedControls(html)).toEqual([]);
  });

  it("draws the switch on the watched surfaces as well, and reads them on until someone refuses", () => {
    // ADR-110: the exemption became a default instead of an immunity, which is what the person asked
    // for — "all mcp tool to have the head(chip) button as it is already for the google-search". The
    // quote stays their exact 2026-10 words about the search row as it shipped then; ADR-183 retired
    // that row on 2026-11-14, and the law the sentence drove — every row gets its own switch — did not
    // go with it.
    // Both rows here are exempt and neither has ever been clicked, so the backend sends the grant as
    // *on* for both: the browser this build opened, and a desktop server recognised off its
    // advertisement. The panel draws what it is told and does not infer either way.
    const html = render({
      panel: surface({
        servers: [
          server({
            source: "browser",
            editable: false,
            updatable: true,
            package: "",
            head_exempt: true,
            head_allowed: true,
          }),
          server({ name: "windows-mcp", head_exempt: true, head_allowed: true }),
        ],
      }),
    });
    expect(headButtons(html)).toHaveLength(2);
    for (const button of headButtons(html)) {
      expect(button).toContain('data-on="true"');
      expect(button).toContain('aria-pressed="true"');
    }
    // The enable switch stays: exemption was never about whether the server may run.
    expect(html).toContain(">turn off<");
    expect(untippedControls(html)).toEqual([]);
    expect(duplicateTooltipIds(html)).toEqual([]);
  });

  it("reads a watched surface off once its refusal is on file", () => {
    // The other half of the pair above: the row is still exempt — it is still a desktop — and the
    // switch is still there; only its position moved, because the file now names a refusal.
    const html = render({
      panel: surface({
        servers: [server({ name: "windows-mcp", head_exempt: true, head_allowed: false })],
      }),
    });
    expect(headButton(html)).toContain('data-on="false"');
    expect(headButton(html)).toContain('aria-pressed="false"');
    expect(html).toContain("Refused in head mode");
    expect(untippedControls(html)).toEqual([]);
  });

  it("says what switching off a watched surface costs, in that surface's words", () => {
    // The one thing this control can do that no other row's can: refuse the surface the person is
    // looking at. Said before the click, and named as the surface it is — a browser window and a
    // desktop are different things to lose.
    const desktop = render({
      panel: surface({
        servers: [server({ name: "windows-mcp", head_exempt: true, head_allowed: true })],
      }),
    });
    expect(desktop).toContain("one of the surfaces you are already looking at");
    expect(desktop).toContain("can no longer drive the desktop you are looking at");
    const browser = render({
      panel: surface({
        servers: [
          server({
            source: "browser",
            editable: false,
            updatable: true,
            package: "",
            head_exempt: true,
            head_allowed: true,
          }),
        ],
      }),
    });
    expect(browser).toContain("can no longer drive the browser window this app opened");
    expect(untippedControls(desktop)).toEqual([]);
    expect(untippedControls(browser)).toEqual([]);
  });

  it("says the switch is about the chip, and what leaving it off costs", () => {
    const html = render({ panel: surface({ servers: [server({ name: "metered" })] }) });
    // The switch means nothing without the chip, so the sentence has to name it; and the cost of
    // the default has to be said before the click, like every other refusal in this panel.
    expect(html).toContain("With the head/headless chip on");
    expect(html).toContain("tools are not offered to the model");
    expect(html).toContain("In headless mode this switch changes nothing");
    expect(html).toContain("allow this server in front of you");
    // ADR-110 retired the sentence that told an ordinary row's reader that the watched surfaces had
    // no switch, because they have one now — and the sentence named a control that was not there.
    expect(html).not.toContain("have no switch");
    expect(untippedControls(html)).toEqual([]);
  });

  it("will not take a head grant from a window that is not talking to the backend", () => {
    const offline = render({ online: false });
    expect(headButton(offline)).toContain("disabled");
    expect(untippedControls(offline)).toEqual([]);
  });
});

describe("copying a read-only row into the add form", () => {
  /**
   * A copy of `mcp/own.py`'s `_NAME`, and deliberately a copy.
   *
   * The panel mirrors the rule for a hint and the store still refuses, so nothing here would notice the
   * two drifting apart except this: making the fold's output a claim under the same pattern means a
   * change to one has to be a change to the other, in a test that says so.
   */
  const ADDABLE = /^[a-z0-9][a-z0-9_-]{0,63}$/;

  it("folds a name the add form would refuse into one it takes", () => {
    // A row found in another tool's configuration is named by whatever key that file happened to use,
    // and that key never had to satisfy the rule a Maximus name has to satisfy — it was never going to
    // become a tool name here. Copying it as it stood filled the box with a name the add button then
    // refused, which made the one control that turns a read-only row into an owned one a dead end with
    // a greyed submit on it.
    expect(copyableName("Playwright MCP")).toBe("playwright-mcp");
    expect(copyableName("@scope/mcp.server")).toBe("scope-mcp-server");
    expect(copyableName("  Filesystem  ")).toBe("filesystem");
    // A name that already fits the rule is left exactly as it was.
    expect(copyableName("filesystem")).toBe("filesystem");
    // The 64-character cut belongs to the rule, and a slice can leave a dash at the end that the rule
    // would take and a person would not choose.
    expect(copyableName("x".repeat(70))).toHaveLength(64);
    expect(copyableName(`${"x".repeat(63)}-y`)).toBe("x".repeat(63));
    for (const name of ["Playwright MCP", "@scope/mcp.server", "x".repeat(70), "9lives", "a_b-c"]) {
      expect(ADDABLE.test(copyableName(name))).toBe(true);
    }
    // A key that is all punctuation has no readable name inside it. Inventing one — `server`, `copy`,
    // a timestamp — would file a definition under a name the person never wrote and would not
    // recognise, so the empty box stays empty and the add button stays greyed until they fill it.
    expect(copyableName("!!!")).toBe("");
    expect(copyableName("")).toBe("");
  });

  it("says on the copy button that the name is the one box not copied as it stands", () => {
    // The fold is invisible unless it is said: a person comparing the row above the form to the box
    // below it is looking at two different spellings, and the second is about to become a tool name.
    const html = render({
      panel: surface({
        servers: [
          server({
            name: "Playwright MCP",
            source: "claude-user",
            editable: false,
            updatable: false,
          }),
        ],
      }),
    });
    expect(html).toContain("copy to mine");
    expect(html).toContain("name is the one box not copied as it stands");
    expect(html).toContain("lower-cased and the rest folded to dashes");
    expect(duplicateTooltipIds(html)).toEqual([]);
    expect(untippedControls(html)).toEqual([]);
  });
});

describe("the delegated worker in the tool-server panel", () => {
  /**
   * ADR-028's sixth property is that a delegation is visible, and the row carries the directory.
   * What only this line carries is the *bounds* — how many delegations one answer may make, how
   * long each may run, how much of its reply the model reads — and a person approving a call whose
   * whole effect is "run a program somewhere else" needs those before they click, not afterwards.
   */
  it("says nothing about a worker this build cannot have", () => {
    // The normal case: `[delegation].enabled` was false when the process started, so there is no
    // surface on the wire and no sentence drawn over a capability this process does not have.
    const html = render();
    expect(html).not.toContain("Delegation");
  });

  it("names the directory and the three bounds when a worker is armed", () => {
    const html = render({ delegation: delegationStatus() });
    expect(html).toContain("Delegation:");
    expect(html).toContain("is running as a worker in");
    expect(html).toContain("<code>worker</code>");
    expect(html).toContain("<code>D:\\work\\scratch</code>");
    expect(html).toContain("at most 1 task,");
    expect(html).toContain("300 seconds each");
    expect(html).toContain("8000 characters");
    // The tier, in the same breath as the directory: this is the one row whose tools the permission
    // table refuses by default, and the panel that says "code execution" is what makes the
    // `[permissions].allow` entry in the config file legible to the person reading the row.
    expect(html).toContain("code execution");
    expect(html).toContain("It brings its own inference");
    expect(duplicateTooltipIds(html)).toEqual([]);
    expect(untippedControls(html)).toEqual([]);
  });

  it("says a worker that was armed is not a worker that answered", () => {
    // `armed` is "this process resolved a spawn"; `connected` is "a session is open". Collapsing
    // them is how a panel comes to report a running program that never started one.
    const html = render({ delegation: delegationStatus({ connected: false }) });
    expect(html).toContain("is armed as a worker in");
    expect(html).not.toContain("is running");
  });

  it("draws no line for a frame that says the capability is off, whatever else it carries", () => {
    // The backend contract is that a disabled `[delegation]` sends no field at all, and
    // `test_hello_carries_no_delegation_field_when_the_section_is_off` pins that wire-side.
    // This is the second layer: the sentence "Delegation is on in this build's configuration"
    // is drawn from the frame's own `enabled`, not from the frame's presence — the real window
    // painted that lie on 2026-10-30 when the `create_app` call site handed the service over
    // regardless of the config, and a panel that checks the word it is about to say cannot
    // repaint it.
    const html = render({
      delegation: delegationStatus({ enabled: false, armed: false, connected: false }),
    });
    expect(html).not.toContain("Delegation");
  });

  it("calls a refusal a refusal, and sends the reader to where the reason is", () => {
    // A row that reads *enabled* while nothing is armed is the fake success this app refuses
    // everywhere else, so the sentence has to say no worker started — and must not present the
    // directory it refused as a directory anything is standing in.
    const html = render({
      delegation: delegationStatus({
        available: false,
        armed: false,
        connected: false,
        problems: ["[delegation].working_directory cannot be used: D:\\work\\scratch does not exist"],
      }),
      panel: surface({
        problems: ["[delegation].working_directory cannot be used: D:\\work\\scratch does not exist"],
      }),
    });
    expect(html).toContain("started no worker");
    expect(html).not.toContain("as a worker in");
    expect(html).not.toContain("at most 1 task");
    expect(html).toContain("working_directory cannot be used");
  });
});

describe("the MCP panel: the registry box and an input method", () => {
  // The registry search is a `<form>`, so the Enter that commits a word an input method is still
  // holding does not just fire a handler this page owns — it is the browser's implicit submit, and
  // the half-composed fragment went out to registry.modelcontextprotocol.io. A handler can decline
  // to act; a form submit has to be cancelled, so this guard calls `preventDefault` on the
  // composition keystroke instead. Same predicate as `Composer.tsx` and `MemoryPanel.tsx`.
  it("tells a committed keystroke from a composition keystroke", () => {
    expect(imeComposing({ nativeEvent: { isComposing: false }, keyCode: 13 })).toBe(false);
    expect(imeComposing({ nativeEvent: { isComposing: true }, keyCode: 13 })).toBe(true);
    expect(imeComposing({ nativeEvent: { isComposing: false }, keyCode: 229 })).toBe(true);
    expect(imeComposing({ nativeEvent: {}, keyCode: 13 })).toBe(false);
  });

  it("cancels the implicit submit of a composition keystroke", () => {
    // The registry input used to have no keydown handler at all — the submit was the browser's, and
    // the form's `onSubmit` cannot see the composition: its native event is a `SubmitEvent`, which
    // carries no `isComposing`. So the guard sits on the box, ahead of the submit.
    expect(mcpPanelSource).toContain(
      'if (event.key === "Enter" && imeComposing(event)) event.preventDefault();',
    );
  });
});

describe("the character rules say themselves (ADR-191)", () => {
  /*
    (ADR-191, the person's 2026-11-15 ask) Every input box with a character constraint states
    its rule where the rule lives — the tooltip — and breaking one raises a popup instead of a
    greyed button saying nothing. There is no jsdom to type a broken value into a box, so the
    violation states themselves are out of this tier's reach; what it CAN hold the source to,
    by the `?raw` precedent above (the bundle-path pin, the registry-keystroke pin), is the two
    things that make the promise: the sentences, and the element a violation renders into.
  */
  it("the name rule is one spelled-out sentence, shared by the tooltip and the popup", () => {
    // One constant, not two copies that can drift: the tooltip that teaches the rule and the
    // message that reports breaking it quote the same string.
    expect(mcpPanelSource).toContain(
      '"lowercase letters, digits, dash or underscore, starting with a letter or digit, and at most 64 of them"',
    );
    expect(mcpPanelSource).toMatch(/NAME_TIP =[\s\S]{0,600}\$\{NAME_RULE\}/);
    expect(mcpPanelSource).toMatch(
      /function nameProblemFor[\s\S]{0,220}return[\s\S]{0,140}NAME_RULE/,
    );
  });
  it("a broken box raises a popup with role=alert — four boxes, four sites", () => {
    // The local name, the remote name, the environment lines and the header lines. The quiet
    // `server-hint` paragraphs stay for the always-true laws; these appear only when a value
    // actually breaks, and `role="alert"` means they are announced, not waited to be hovered.
    expect(
      (mcpPanelSource.match(/<p className="field-problem" role="alert">/g) ?? []).length,
    ).toBeGreaterThanOrEqual(4);
  });
  it("the boxes that speak to the wire name their own rule before the round trip", () => {
    expect(mcpPanelSource.match(/one KEY=value per line/g)).toHaveLength(2);
    expect(mcpPanelSource).toContain('"every line needs an ="');
    // The registry search box rides this one because it is the same promise in the same
    // posture: its `maxLength={QUERY_CHARS}` is a wire law (the comment at the constant says
    // a longer phrase is dropped by `parse_command` in silence), and the row's own audit
    // caught that the ceiling was spelled nowhere above the box itself. (ADR-191, the
    // person's 2026-11-15 ask.)
    expect(mcpPanelSource).toMatch(
      /\$\{QUERY_CHARS\} characters, and the box stops typing past that\./,
    );
  });
});
