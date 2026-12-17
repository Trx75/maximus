#!/usr/bin/env node
/**
 * Portable probe: does the staged directory run as an application, on its own?
 *
 * `scripts/package.ps1` stages `dist\portable\Maximus\` — the release shell, the PyInstaller
 * sidecar folder, and the licence texts. This probe launches that directory the way a user
 * would (the exe, with no repository, no venv, no Node and no Rust in its environment) and
 * measures four claims:
 *
 *   1. The shell starts a backend that is *the bundled one*: the process serving the port is
 *      `maximus-backend.exe` from inside the staged directory, and no `python.exe` from the
 *      repository venv is involved. A packaged build that silently fell back to a venv would
 *      look fine on this machine and be dead on the next one.
 *   2. The frozen backend works at runtime, not just at import time: it opens its SQLite store
 *      and log directory in the data directory it was told to use, and it answers HTTP.
 *   3. Packaging did not loosen anything: an unauthenticated request to that port is still
 *      refused, and the session token never appears in the shell's own output.
 *   4. Killing the shell takes the bundled backend with it and releases the port — the same
 *      failure mode `supervision-probe.mjs` found through the venv, arriving through a
 *      different process tree.
 *   5. Someone who has never seen this repository can start it: the directory carries its
 *      instructions and a checker, and the checker is *run* here against the staged directory
 *      instead of being read. A shipped script that does not parse on the target machine is
 *      worse than none, and this file's own history has one (ADR-052 item 9).
 *   6. The manual travels and is reachable: the pages sit beside the frozen executable where
 *      `helppages.py` looks, the shipped sidecar declares the `help` capability that draws the
 *      window's button, and `help.open` answers with a frame naming a path inside this bundle
 *      (ADR-059). A browser window may open on the machine running this probe — that is the
 *      feature working, and the reason the claim is a frame rather than a visible window.
 *   7. The microphone can be opened on a machine with nothing installed. The bundle carries its own
 *      ffmpeg, the frozen sidecar resolves the capture path to that copy and calls it `bundled`, the
 *      staged copy runs under the libraries staged beside it, its licence text and provenance note
 *      travel with it, and the sidecar reads the same capture devices out of it that the binary
 *      lists — the listing is parsed, not assumed (ADR-142).
 *   8. The tool panel's bundle installs have a uv to start even on a machine with nothing
 *      installed: the bundle carries `tools\uv\uv.exe` on **every** build (there is no `-NoUv`), at
 *      exactly the address `mcp\bundles.py::find_uv` reads, the staged exe answers `--version`,
 *      and both licence texts plus a provenance note travel beside it (ADR-154). Its absence is
 *      a packaging failure, not a build variant.
 *
 * What this probe cannot measure, and says so instead of passing it:
 *
 *   - What the WebView *shows*. Remote debugging is compiled out of a release build (`main.rs`,
 *     `#[cfg(debug_assertions)]` on `browser_args`), so there is no CDP endpoint to attach to
 *     and no rendered-page checks here. Those claims belong to `webview-probe.mjs` and
 *     `supervision-probe.mjs`, which drive a debug build. The help chip is the same limitation:
 *     what follows asks the *sidecar* the question the chip asks, and a hand on the chip in a
 *     rendered release window stays a `webview-probe.mjs` claim. What this probe can measure is where
 *     the window went: it occupies the dev server's port and fails the bundle if the shell asks
 *     it for a page, which is how a shell that embeds no page at all shows up here rather than
 *     only on whoever double-clicks it (ADR-054).
 *   - The setup program's own UI. Nothing here clicks through a wizard, answers an elevation
 *     prompt or asks what SmartScreen says about an unsigned exe. What it can do is measure what
 *     that program produced: pass the installed directory as the first argument and every check
 *     below runs there instead of in the staged directory (ADR-085) — which is the difference
 *     between "the installer ran" and "what it installed is an application".
 *   - A machine without this repository. That needs a clean VM; until it has one, this probe
 *     proves the directory is self-contained by construction (it spawns nothing from the repo)
 *     rather than by environment.
 *
 * It never starts, stops or reconfigures Strata, and it points the run at a throwaway data
 * directory so a packaged build never touches the real one under %LOCALAPPDATA%\Maximus.
 *
 * Run with `node scripts/portable-probe.mjs [directory]` after `pwsh -File scripts\package.ps1`.
 * The directory defaults to `dist\portable\Maximus`; naming it is how the copy an installer
 * produced gets the same checks (`scripts\make-installer.ps1`). The count is printed by the run
 * rather than quoted here, because it moves whenever a check is added.
 */

import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import http from "node:http";
import net from "node:net";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
// The staged directory by default, or any directory named on the command line. The installer's
// product gets measured by these same checks (`node scripts\portable-probe.mjs <installed
// dir>`); a probe that could only look at one path would let an installed copy drift from the
// bytes the setup exe carried, and nobody would notice.
const STAGE = process.argv[2] ? path.resolve(process.argv[2]) : path.join(ROOT, "dist", "portable", "Maximus");
const SHELL = path.join(STAGE, "maximus.exe");
const SIDECAR = path.join(STAGE, "maximus-backend", "maximus-backend.exe");
const NOTICES = path.join(STAGE, "THIRD-PARTY-NOTICES.md");
const OWN_LICENSE = path.join(STAGE, "LICENSE");
const HOSTS = path.join(STAGE, "maximus-backend", "_internal", "maximus", "voice", "hosts");
// The set of hosts is written down in the source, not in this file. The check used to name two
// files; a third host (default-input-host.ps1, the default-microphone lookup) then failed a
// bundle that was packaged correctly — a probe that hard-codes a file list rots the day someone
// adds a file, so it compares the bundle against the directory the recipe copies from instead.
const SOURCE_HOSTS = path.join(ROOT, "backend", "maximus", "voice", "hosts");
const DATA_DIR = path.join(ROOT, "data", "portable-probe");

let failures = 0;
let checks = 0;
let stage = "startup";
let watchdog = null;

function armWatchdog(seconds = 150) {
  clearTimeout(watchdog);
  watchdog = setTimeout(() => {
    console.log(`\n  FAIL  watchdog: no progress for ${seconds}s while in "${stage}"`);
    process.exit(2);
  }, seconds * 1000);
  watchdog.unref();
}
armWatchdog();

function section(name) {
  stage = name;
  armWatchdog();
  console.log(`\n${name}`);
}

function check(ok, label, detail = "") {
  checks += 1;
  armWatchdog();
  if (ok) console.log(`  ok    ${label}${detail ? ` — ${detail}` : ""}`);
  else {
    failures += 1;
    console.log(`  FAIL  ${label}${detail ? ` — ${detail}` : ""}`);
  }
}

const note = (label, detail = "") => console.log(`  --    ${label}${detail ? ` — ${detail}` : ""}`);

// ------------------------------------------------------------------ process inspection
// Same reason as in supervision-probe.mjs: the question is *which* process belongs to this
// launch, and only the CIM store answers it with a parent link and an executable path.
async function ps(script) {
  return new Promise((resolve) => {
    const child = spawn("pwsh", ["-NoProfile", "-NonInteractive", "-Command", script], {
      stdio: ["ignore", "pipe", "pipe"],
    });
    let out = "";
    let err = "";
    child.stdout.on("data", (chunk) => (out += chunk.toString()));
    child.stderr.on("data", (chunk) => (err += chunk.toString()));
    child.once("exit", (code) => resolve({ code, out: out.trim(), err: err.trim() }));
  });
}

/**
 * The JSON a command printed, or null. A CLI that logs a line before its report is not broken —
 * the report is still the last object on stdout — so the outer braces are tried before giving up.
 */
function parseJson(text) {
  try {
    return JSON.parse(text);
  } catch {
    /* fall through to the slice */
  }
  const start = text.indexOf("{");
  const end = text.lastIndexOf("}");
  if (start >= 0 && end > start) {
    try {
      return JSON.parse(text.slice(start, end + 1));
    } catch {
      /* reported by the check that asked */
    }
  }
  return null;
}

/**
 * The bundled sidecar's own handshake: `serve --port 0` prints one JSON object on stdout with the
 * port and the session token — the same door the desktop shell reads, and the only channel it has.
 * Used by the help checks below, which ask the *shipped executable* a question rather than asking
 * the repository's Python the same question and hoping the answer travels.
 */
function sidecarHandshake(child, ms = 30_000) {
  return new Promise((resolve, reject) => {
    let buffer = "";
    const timer = setTimeout(() => reject(new Error(`no handshake from the bundled sidecar within ${ms / 1000}s`)), ms);
    child.stdout.on("data", (chunk) => {
      buffer += chunk.toString();
      const line = buffer.split("\n").find((candidate) => candidate.trim().startsWith("{"));
      if (!line) return;
      clearTimeout(timer);
      const parsed = parseJson(line.trim());
      if (parsed) resolve(parsed);
      else reject(new Error(`the handshake line was not JSON: ${line.trim().slice(0, 120)}`));
    });
    child.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`the bundled sidecar exited (${code}) before handing a port`));
    });
  });
}

/** A session ticket, the way the shell gets one. */
async function sessionTicket(port, token) {
  const response = await fetch(`http://127.0.0.1:${port}/api/session`, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!response.ok) throw new Error(`session exchange failed: HTTP ${response.status}`);
  return (await response.json()).ticket;
}

/**
 * The next frame of a given type off a live socket, or null if none arrives. `type` may be a
 * predicate, because the honest question about the help command is "did it answer at all" — both of
 * its answers are legitimate outcomes and only silence is a defect.
 */
function frameOfType(socket, type, ms = 10_000) {
  const wanted = typeof type === "function" ? type : (name) => name === type;
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve(null), ms);
    const onMessage = (frame) => {
      let event = null;
      try {
        event = JSON.parse(frame.data);
      } catch {
        return;
      }
      if (!event || !wanted(event.type)) return;
      clearTimeout(timer);
      socket.removeEventListener("message", onMessage);
      resolve(event);
    };
    socket.addEventListener("message", onMessage);
  });
}

/** Processes of this launch, by image name, with the pid that started them and their path. */
async function processes(named) {
  const { out } = await ps(
    `Get-CimInstance Win32_Process -Filter "Name='${named}'" | ` +
      `ForEach-Object { "$($_.ProcessId)|$($_.ParentProcessId)|$($_.ExecutablePath)" }`,
  );
  return out
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const [pid, ppid, exe] = line.split("|");
      return { pid: Number(pid), ppid: Number(ppid), exe: exe ?? "" };
    });
}

function listening(port) {
  return new Promise((resolve) => {
    if (!Number.isInteger(port) || port <= 0) return resolve(false);
    const socket = net.connect({ host: "127.0.0.1", port });
    const done = (result) => {
      socket.destroy();
      resolve(result);
    };
    socket.setTimeout(1500);
    socket.once("connect", () => done(true));
    socket.once("timeout", () => done(false));
    socket.once("error", () => done(false));
  });
}

async function killProcess(pid) {
  await ps(`Stop-Process -Id ${pid} -Force -ErrorAction SilentlyContinue`);
}

const mtime = (file) => {
  try {
    return statSync(file).mtimeMs;
  } catch {
    return null;
  }
};

/** The shell's own statement of what it published, one line per launch. */
function handshakes(stream) {
  const seen = [];
  const queue = [];
  const waiters = [];
  let pending = "";

  stream.on("data", (chunk) => {
    pending += chunk.toString();
    const lines = pending.split("\n");
    pending = lines.pop() ?? "";
    for (const line of lines) {
      const match = /^maximus: backend (\S+) on 127\.0\.0\.1:(\d+) \(protocol v(\d+)\)/.exec(line.trim());
      if (!match) continue;
      const launch = { version: match[1], port: Number(match[2]), protocol: Number(match[3]), line: line.trim() };
      seen.push(launch);
      const waiter = waiters.shift();
      if (waiter) waiter(launch);
      else queue.push(launch);
    }
  });

  return {
    ports: () => seen.map((launch) => launch.port),
    async next(timeoutMs = 120_000) {
      if (queue.length) return queue.shift();
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(`no backend launch reported within ${timeoutMs}ms`)), timeoutMs);
        waiters.push((launch) => {
          clearTimeout(timer);
          resolve(launch);
        });
      });
    },
  };
}

// ------------------------------------------------------------------- staged tooling
// A small runner for the node and the packages the bundle carries. Deliberately not the repo's
// node: the whole question is whether *these* files work, so the executable and the working
// directory both come from the staged directory.
function runProgram(exe, args, cwd, timeoutMs = 60_000) {
  return new Promise((resolve) => {
    mkdirSync(cwd, { recursive: true });
    const child = spawn(exe, args, { cwd, stdio: ["ignore", "pipe", "pipe"] });
    let out = "";
    let err = "";
    child.stdout.on("data", (chunk) => (out += chunk.toString()));
    child.stderr.on("data", (chunk) => (err += chunk.toString()));
    const timer = setTimeout(() => {
      child.kill();
      resolve({ code: null, timedOut: true, out, err });
    }, timeoutMs);
    child.once("error", (error) => {
      clearTimeout(timer);
      resolve({ code: null, out, err: `${err} ${error.message}`.trim() });
    });
    child.once("exit", (code) => {
      clearTimeout(timer);
      resolve({ code, out: out.trim(), err: err.trim() });
    });
  });
}

/**
 * A newline-delimited JSON-RPC client over the server's stdio — the transport MCP defines, and
 * the minimum needed to ask the staged server for its tools and drive one page. The application
 * uses the MCP Python SDK for this; a probe that used the same code it was testing would prove
 * the code, not the bundle, so this one is hand-rolled and about forty lines.
 */
function mcpSession(exe, args, cwd = STAGE) {
  mkdirSync(cwd, { recursive: true });
  const child = spawn(exe, args, { cwd, stdio: ["pipe", "pipe", "pipe"] });
  let stderr = "";
  child.stderr.on("data", (chunk) => (stderr += chunk.toString()));
  const pending = new Map();
  let buffer = "";
  let stdout = "";
  child.stdout.on("data", (chunk) => {
    stdout += chunk.toString();
    buffer += chunk.toString();
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const line of lines) {
      if (!line.trim()) continue;
      let message;
      try {
        message = JSON.parse(line);
      } catch {
        continue;
      }
      const waiter = pending.get(message.id);
      if (!waiter) continue;
      pending.delete(message.id);
      clearTimeout(waiter.timer);
      if (message.error) waiter.reject(new Error(`${message.error.code}: ${message.error.message}`));
      else waiter.resolve(message.result);
    }
  });
  let nextId = 1;
  const send = (payload) => {
    child.stdin.write(`${JSON.stringify(payload)}\n`);
  };
  return {
    stderr: () => stderr,
    call(method, params, timeoutMs = 90_000) {
      const id = nextId++;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          pending.delete(id);
          reject(new Error(`${method} unanswered after ${timeoutMs}ms — stderr: ${stderr.slice(-300) || "nothing"} · stdout: ${stdout.slice(-200) || "nothing"}`));
        }, timeoutMs);
        pending.set(id, { resolve, reject, timer });
        send({ jsonrpc: "2.0", id, method, params });
      });
    },
    notify(method, params) {
      send({ jsonrpc: "2.0", method, params });
    },
    close() {
      for (const waiter of pending.values()) clearTimeout(waiter.timer);
      pending.clear();
      child.stdin.end();
      child.kill();
    },
  };
}

// ---------------------------------------------------------------------------- main

if (!existsSync(SHELL)) {
  console.log(`FAIL  ${SHELL} does not exist — stage it with: pwsh -File scripts\\package.ps1`);
  process.exit(2);
}

// A throwaway data directory, and a fresh one: the storage check below means nothing if the
// files were already there. The packaged default is %LOCALAPPDATA%\Maximus — the user's real
// settings and memory — so pointing MAXIMUS_DATA_DIR elsewhere is not tidiness, it is the point.
try {
  rmSync(DATA_DIR, { recursive: true, force: true });
} catch {
  /* reported by the storage check if the run then writes nothing */
}

// The packaged default data directory. It probably exists and holds the user's real settings
// and memory, so the check is "its store did not move during this run", not "it is absent".
const realStore = path.join(process.env.LOCALAPPDATA ?? "", "Maximus", "maximus.db");
const realStoreBefore = mtime(realStore);

let shell = null;
const shellOutput = { stderr: "", stdout: "" };
const seenPids = new Set();

try {
  section("the staged directory");
  check(existsSync(SIDECAR), "the sidecar the shell will look for is in the bundle", path.relative(ROOT, SIDECAR));
  const hosts = existsSync(HOSTS) ? readdirSync(HOSTS).filter((f) => f.endsWith(".ps1")).sort() : [];
  const sourceHosts = existsSync(SOURCE_HOSTS)
    ? readdirSync(SOURCE_HOSTS).filter((f) => f.endsWith(".ps1")).sort()
    : [];
  check(
    hosts.length > 0 && hosts.join() === sourceHosts.join(),
    "every PowerShell voice host the recipe copies travelled into the frozen build",
    `bundle: ${hosts.join(", ") || "none"} · source: ${sourceHosts.join(", ") || "unreadable"}`,
  );
  const noticesBytes = existsSync(NOTICES) ? statSync(NOTICES).size : 0;
  check(
    noticesBytes > 100_000,
    "the licence texts travel with the build",
    `${noticesBytes.toLocaleString("en-US")} bytes of THIRD-PARTY-NOTICES.md`,
  );
  // The tree's own terms, beside the third-party texts (ADR-103). A bundle carrying 295 licence
  // texts of other people's code and no licence of its own was the gap SECURITY.md §8 stated for
  // a year; this check is what keeps "the bundle carries the terms" from being prose again.
  const ownLicence = existsSync(OWN_LICENSE) ? readFileSync(OWN_LICENSE, "utf8") : "";
  check(
    ownLicence.includes("Permission is hereby granted, free of charge") &&
      /^Copyright \(c\) \d{4} \S+/m.test(ownLicence),
    "the bundle carries the tree's own licence, with a copyright line",
    existsSync(OWN_LICENSE)
      ? `LICENSE ${statSync(OWN_LICENSE).size.toLocaleString("en-US")} bytes, MIT text and a copyright line read`
      : "no LICENSE at the bundle root",
  );
  // A block opened by a fence and never closed swallows every heading after it. The first
  // version of the generator emitted one fence per licence text: the file had the right size,
  // the right headings and every text in it, and rendered as a single block running to the end.
  // Size alone could not see that, so the shape is checked here — and it used to be checked by
  // counting the lines that are exactly "```" and asking for an even number, which broke the
  // day ADR-071 gave the file a "```json" header block: that opener carries an info string, so
  // the count never saw it, the closer was counted, and a structurally correct file started
  // failing on odd parity — measured 2026-10-23, 591 "fence lines · 295.5 blocks". Parity was
  // the wrong question regardless: an even count also passes a file whose middle block closed
  // early and swallowed the next heading. So the fences are walked the way a renderer walks
  // them: a block opens at a run of three or more ` or ~, and closes only at a run of the same
  // character, at least as long, with nothing after it. Two things then have to hold — nothing
  // is still open at the end of the file, and no closed block contains one of the file's own
  // entry headings — an entry heading inside a block is the licence text after an embedded
  // fence running on past its own section, the same defect arriving from the other side. The
  // pattern is the generator's entry form, `` ### `name` version ``, and not any heading: a
  // licence text is free to contain markdown of its own, and the first version of this
  // assertion counted `# ---...` comment rules as trapped headings and failed a correct file.
  // Measured again on 2026-10-27 for the same reason with a different shape: the Apache-2.0
  // text staged for the tool servers opens with `### Terms and Conditions for use,
  // reproduction, and distribution`, which a bare `^###` pattern reads as a swallowed heading
  // and which no renderer does anything with at all, being inside a code block.
  // The other half of the assertion is the count the file makes about itself: the machine block
  // claims one entry per component in each population, and every one of those claims has to show
  // up as a heading outside a block — 426 headings for 58 + 114 + 12 + 242 on the 2026-10-27
  // bundle. A block left open swallows headings and the two numbers come apart even when the
  // file's size, its fence parity and its first screen all still look right.
  const notices = existsSync(NOTICES) ? readFileSync(NOTICES, "utf8") : "";
  // split on CRLF as well as LF: the generator writes this file in Python text mode, which
  // means CRLF on Windows, and `(.*)$` in the fence match cannot cross a stray carriage
  // return — the first version of this scan matched nothing at all on the staged file.
  const noticesLines = notices.split(/\r?\n/);
  const entryHeading = /^###\s+`/; // the generator's own form: ### `name` version
  let closedBlocks = 0;
  let trappedHeadings = 0;
  let headingsOutside = 0;
  let openFence = null; // { char, length, line } — the block currently being read
  for (const [i, line] of noticesLines.entries()) {
    const m = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (!m) {
      if (openFence === null && entryHeading.test(line)) headingsOutside++;
      continue;
    }
    const info = m[2].trim();
    if (openFence === null) {
      openFence = { char: m[1][0], length: m[1].length, line: i + 1 };
    } else if (m[1][0] === openFence.char && m[1].length >= openFence.length && info === "") {
      closedBlocks++;
      for (let k = openFence.line; k < i; k++) if (entryHeading.test(noticesLines[k])) trappedHeadings++;
      openFence = null;
    }
  }
  // What the file says it contains, from the same block the About panel reads.
  let claimedEntries = -1;
  try {
    const block = notices.match(/```json\r?\n([\s\S]*?)\r?\n```/);
    const counts = JSON.parse(block ? block[1] : "{}")?.counts ?? {};
    claimedEntries =
      [counts.python, counts.mcp_python, counts.node_tools, counts.rust].every((n) =>
        Number.isInteger(n),
      )
        ? counts.python + counts.mcp_python + counts.node_tools + counts.rust
        : -1;
  } catch {
    claimedEntries = -1;
  }
  check(
    closedBlocks > 0 &&
      openFence === null &&
      trappedHeadings === 0 &&
      claimedEntries > 0 &&
      headingsOutside === claimedEntries,
    "every licence text in the notices file is a closed block, and every claimed entry has one",
    `${closedBlocks.toLocaleString("en-US")} closed blocks · ` +
      `${headingsOutside.toLocaleString("en-US")} entry headings outside a block vs ` +
      `${claimedEntries.toLocaleString("en-US")} claimed by the machine block` +
      (openFence !== null ? ` · a block opened at line ${openFence.line} never closed` : "") +
      (trappedHeadings > 0
        ? ` · ${trappedHeadings} heading(s) trapped inside a block`
        : ""),
  );
  // A stranger's first two files. The recipe stages them, so a missing one is a packaging
  // failure rather than a documentation gap. The checker is then *run*, with a throwaway data
  // directory so it cannot touch the real per-user store: a shipped script that does not parse
  // on the machine it ships to is worse than no script, and "it is only a text file" is how the
  // mcp-probe got left unrunnable (ADR-052).
  const readme = path.join(STAGE, "readme.txt");
  const starter = path.join(STAGE, "start.ps1");
  check(
    existsSync(readme) && existsSync(starter),
    "the directory tells a stranger how to start it",
    `readme.txt ${existsSync(readme) ? statSync(readme).size.toLocaleString("en-US") : "missing"} · ` +
      `start.ps1 ${existsSync(starter) ? statSync(starter).size.toLocaleString("en-US") : "missing"} bytes`,
  );
  if (existsSync(starter)) {
    const checkerDir = path.join(ROOT, "data", "portable-probe-checker");
    rmSync(checkerDir, { recursive: true, force: true });
    const checker = await ps(
      `& "${starter}" -CheckOnly -DataDir "${checkerDir}"; "exit=$LASTEXITCODE"`,
    );
    const lines = `${checker.out}\n${checker.err}`.split("\n");
    // A line the checker *tagged* as broken. The first attempt matched /FAIL/ anywhere, and the
    // summary line — "17 ok, 1 warn, 0 FAIL, 3 not checked" — made a clean run look broken.
    const broken = lines
      .filter((line) => /^\s*FAIL\s/.test(line))
      .map((line) => line.trim());
    check(
      checker.code === 0 && broken.length === 0,
      "the shipped checker runs here and finds nothing broken",
      `exit ${checker.code} · ${lines.filter((l) => /^\s+(ok|warn|FAIL|--)/.test(l)).length} lines printed` +
        (broken.length ? ` · ${broken.join(" / ").slice(0, 200)}` : ""),
    );
    rmSync(checkerDir, { recursive: true, force: true });
  }
  // The manual, in the one place the sidecar looks for it (ADR-059). `helppages.py` resolves the
  // folder as `Path(sys.executable).parent / "help"`, and the window draws the help chip only when
  // the process finds an index page there — so the symptom of a bundle that lost the folder is a
  // button that is simply not there, which nobody reports as a bug and nobody notices. The count is
  // measured and not just existence: every page's navigation links all the others, so a partial copy
  // is a site of dead links, and a page without its stylesheet is a wall of unstyled text — the one
  // thing a manual read in the middle of a problem cannot afford.
  const bundleHelp = path.join(STAGE, "maximus-backend", "help");
  const bundlePages = existsSync(bundleHelp)
    ? readdirSync(bundleHelp).filter((name) => name.endsWith(".html")).sort()
    : [];
  const bundleAssets = ["index.html", "settings.html", "help.css", "help.js"].map((name) =>
    existsSync(path.join(bundleHelp, name)) ? name : `${name} MISSING`,
  );
  check(
    bundlePages.length >= 11 && bundleAssets.every((name) => !name.endsWith("MISSING")),
    "the manual travels inside the bundle, beside the executable that resolves it",
    `${bundlePages.length} pages · ${bundleAssets.join(" · ")}`,
  );

  // The runtime this bundle copies has no licence file beside it on the machine that built it.
  // The generator cannot invent the text, so the honest requirement is that the file says so.
  if (existsSync(path.join(STAGE, "tools", "node.exe"))) {
    check(
      /### The node runtime itself/.test(notices),
      "a bundle carrying node.exe carries a section about node.exe",
      `${statSync(path.join(STAGE, "tools", "node.exe")).size.toLocaleString("en-US")} bytes of runtime, ` +
        `${(notices.match(/### The node runtime itself/) ? 1 : 0)} section`,
    );
  }

  // What this bundle would actually hear you with. The complaint this section exists for: a
  // portable folder whose microphone returned word-salad while the source tree it was built from
  // answered correctly. The folder had been built without `-Whisper`, so it heard through whatever
  // recogniser the tester's Windows happens to have, and `[voice].language` had never been applied
  // to that engine at all. A directory walk and an import check both pass on a bundle that cannot
  // load its own weights, so the question goes to the shipped executable, against a throwaway data
  // directory — the state a fresh install is in, where the only weights it can find are its own.
  const listenDir = path.join(ROOT, "data", "portable-probe-voice");
  rmSync(listenDir, { recursive: true, force: true });
  const listen = await ps(`$env:MAXIMUS_DATA_DIR="${listenDir}"; & "${SIDECAR}" voice 2>&1 | Out-String`);
  const heard = parseJson(listen.out);
  check(
    heard !== null && Boolean(heard.asr_engine),
    "the shipped sidecar names the recogniser it would hear you with",
    heard
      ? `${heard.asr_engine} · candidates: ${(heard.asr_candidates ?? []).join(", ") || "none"}`
      : `exit ${listen.code} · ${(listen.err || listen.out).slice(0, 160)}`,
  );
  if (heard) {
    if (existsSync(path.join(STAGE, "maximus-backend", "models", "whisper"))) {
      check(
        Boolean(heard.whisper_shipped_dir) && String(heard.asr_engine).startsWith("whisper:"),
        "the weights staged beside the executable are the ones it resolves to",
        `shipped dir: ${heard.whisper_shipped_dir ?? "null"} · engine: ${heard.asr_engine} · ` +
          `${(heard.asr_candidates ?? []).join(", ")}`,
      );
    } else {
      note(
        "this bundle carries no weights, so it hears through the machine's own recogniser — built with -NoWhisper",
        `engine: ${heard.asr_engine}`,
      );
    }
    // The microphone's ffmpeg (ADR-142). Since 2026-11-03 the bundle carries its own copy, and the
    // claim worth measuring is not that a file is on disk — a directory listing already says that —
    // it is that the *frozen executable*, resolving its own location and walking up from it, answers
    // the capture path with this bundle's copy and calls it `bundled`. That walk is a fact about a
    // PyInstaller layout, and nothing short of running the shipped exe tests it. A bundle built with
    // `-NoFfmpeg` has no tools\ffmpeg; then the machine's own copy answers, and that is reported
    // rather than failed, because it is what the build asked for.
    const bundledFfmpeg = path.join(STAGE, "tools", "ffmpeg", "ffmpeg.exe");
    if (existsSync(bundledFfmpeg)) {
      check(
        Boolean(heard.ffmpeg) &&
          String(heard.ffmpeg).toLowerCase() === bundledFfmpeg.toLowerCase() &&
          heard.ffmpeg_source === "bundled",
        "the shipped sidecar captures through the ffmpeg this bundle carries, and says so",
        `path: ${heard.ffmpeg ?? "none"} · source: ${heard.ffmpeg_source ?? "unnamed"} · ` +
          `${readdirSync(path.join(STAGE, "tools", "ffmpeg")).length} files in tools\\ffmpeg`,
      );
      // Run, not only found: seven DLLs travel beside the exe and a payload that lost one holds an
      // ffmpeg that does not start at all. `-version` loads the image, so it answers only when the
      // staged set is whole.
      const ffmpegRun = await ps(`& "${bundledFfmpeg}" -hide_banner -version 2>&1 | Out-String`);
      const banner = (ffmpegRun.out.match(/ffmpeg version [^\r\n]+/) ?? [""])[0].trim();
      check(
        Boolean(banner),
        "the ffmpeg inside the bundle runs under the libraries staged beside it",
        banner || `exit ${ffmpegRun.code} · ${(ffmpegRun.err || ffmpegRun.out).slice(0, 160)}`,
      );
      // The licence text and the provenance note are the obligation for an LGPL build, and they are
      // exactly the two files a payload can lose while every binary arrives.
      const ffmpegDocs = ["LICENSE.txt", "PROVENANCE.txt"].filter((name) =>
        existsSync(path.join(STAGE, "tools", "ffmpeg", name)),
      );
      check(
        ffmpegDocs.length === 2,
        "the bundled ffmpeg travels with its licence text and a note naming where the bytes came from",
        ffmpegDocs.join(" · ") || "neither file is in tools\\ffmpeg",
      );
      // The listing, not just the binary — the defect this milestone's own build found. The bundled
      // n9.0.2 writes `[in#0 @ …] "Microphone (USB 2.0 Camera)" (audio)` in one flat list where the
      // installed build writes `[dshow @ …]` under a header, and the parser required the prefix, so a
      // correctly staged bundle reported a machine with two microphones as having none. Asking the
      // staged binary and the shipped sidecar the same question is the only shape of that bug which
      // reaches a person, and both numbers are printed because "0 vs 0" and "2 vs 0" are different
      // stories: a machine with no microphone at all stays a pass with the reason named.
      const listing = await ps(
        `& "${bundledFfmpeg}" -hide_banner -f dshow -list_devices true -i dummy 2>&1 | Out-String`,
      );
      const listed = (listing.out.match(/^\s*\[[^\]]*\]\s*"[^"]+"\s*\(audio\)/gm) ?? []).length;
      const reported = Array.isArray(heard.devices) ? heard.devices.length : -1;
      check(
        listed === reported,
        "and the sidecar reads the same capture devices out of it that the binary lists",
        listed === 0 && reported === 0
          ? "neither lists an audio device — this machine has none for the probe to find"
          : `the staged ffmpeg lists ${listed} audio device(s) · the sidecar reported ${reported}`,
      );
    } else {
      note(
        "this bundle carries no ffmpeg — built with -NoFfmpeg, so capture needs one on this machine",
        `the sidecar named: ${heard.ffmpeg ?? "nothing"} (source: ${heard.ffmpeg_source ?? "unnamed"})`,
      );
    }
    // The size picker's data, from the shipped executable. The panel offers every size the product
    // knows and marks each one with what *this* install has, and that marking is this map — the same
    // `voice.whisper.inventory` the log line above came from. Two things can go wrong here and only
    // one of them is a missing file: a frozen sidecar built from a different list than the tree it
    // was staged from (the size list lives in two files, `config.WhisperModelSize` and
    // `KNOWN_MODELS`, because `config.py` cannot import from `voice`), and a map that marks a size
    // usable which the loader then cannot find. So the report's keys are compared against the source
    // they were built from, and the engine in use has to be marked as present.
    const knownSizes = (() => {
      try {
        const src = readFileSync(path.join(ROOT, "backend", "maximus", "voice", "whisper.py"), "utf8");
        const block = src.match(/KNOWN_MODELS: dict\[str, str\] = \{([\s\S]*?)\n\}/)?.[1] ?? "";
        return [...block.matchAll(/"([^"]+)"\s*:/g)].map((found) => found[1]);
      } catch {
        return [];
      }
    })();
    const sizes = heard.whisper_sizes ?? {};
    check(
      knownSizes.length > 0 && JSON.stringify(Object.keys(sizes)) === JSON.stringify(knownSizes),
      "the shipped sidecar lists the sizes the tree it was built from lists",
      `${Object.keys(sizes).length} in the report, ${knownSizes.length} in the source: ` +
        Object.entries(sizes)
          .map(([size, note]) => `${size} — ${note}`)
          .join(" · "),
    );
    const onThisMachine = Object.entries(sizes)
      .filter(([, note]) => note === "on this machine")
      .map(([size]) => size);
    check(
      !String(heard.asr_engine).startsWith("whisper:") ||
        onThisMachine.includes(String(heard.asr_engine).slice("whisper:".length)),
      "the size it would hear you with is marked as being here",
      `engine: ${heard.asr_engine} · on this machine: ${onThisMachine.join(", ") || "none marked"}`,
    );
    // Only about the engine actually in use. An HTTP engine needs nothing installed, and Whisper
    // answers in any language, so a complaint about a missing speech pack is a sentence about
    // System.Speech and about nothing else.
    if (String(heard.asr_engine).startsWith("system:")) {
      const installed = Object.entries(heard.asr_installed_cultures ?? {})
        .map(([id, culture]) => `${id} (${culture})`)
        .join(", ");
      check(
        heard.asr_matched !== false,
        "the recogniser it would use speaks the language the configuration asks for",
        `asked: ${heard.asr_requested_language || "(nothing)"} · installed: ${installed || "none named"}`,
      );
    }
  }
  rmSync(listenDir, { recursive: true, force: true });

  // The retrieval payload (ADR-164), asked of the shipped executable exactly the way the voice is
  // asked. Two failures a directory walk cannot see are the whole reason this is here: PyInstaller
  // collecting `fastembed` but not the piece of its own registry a model load reaches for — the
  // import passes and the load dies — and ADR-161's extractor parsing a PDF in a `spawn` child that,
  // under a frozen executable, re-enters this program's own entry point. `MAXIMUS_DATA_DIR` points at
  // a throwaway and `HF_HUB_OFFLINE=1` closes the network, so a pass can only have come from the
  // weights this bundle staged beside its own executable. A `-NoRag` build carries none, and that is
  // reported rather than failed, because it is what the build asked for.
  const ragDir = path.join(STAGE, "maximus-backend", "models", "rag");
  const ragGraphs = [];
  if (existsSync(ragDir)) {
    const stack = [ragDir];
    while (stack.length) {
      const dir = stack.pop();
      for (const entry of readdirSync(dir, { withFileTypes: true })) {
        if (entry.isDirectory()) stack.push(path.join(dir, entry.name));
        else if (entry.name.endsWith(".onnx")) ragGraphs.push(path.join(dir, entry.name));
      }
    }
  }
  if (existsSync(ragDir)) {
    const ragBytes = ragGraphs.reduce((sum, file) => sum + statSync(file).size, 0);
    check(
      ragGraphs.length > 0,
      "an embedder graph travelled into the bundle beside the executable that looks for it",
      `${ragGraphs.length} ONNX graph(s), ${ragBytes.toLocaleString("en-US")} bytes under maximus-backend\\models\\rag`,
    );
    const embedDir = path.join(ROOT, "data", "portable-probe-rag");
    rmSync(embedDir, { recursive: true, force: true });
    const ragRun = await ps(
      `$env:MAXIMUS_DATA_DIR="${embedDir}"; $env:HF_HUB_OFFLINE="1"; & "${SIDECAR}" documents --self-test 2>&1 | Out-String`,
    );
    const docs = parseJson(ragRun.out);
    const selfTest = docs?.self_test ?? null;
    check(
      selfTest !== null && Boolean(selfTest.ok),
      "the shipped sidecar reads a PDF it wrote and embeds a sentence, off its own staged weights",
      selfTest
        ? `code ${selfTest.code} · extract ${selfTest.extract?.code} · embed ${selfTest.embed?.code}`
        : `exit ${ragRun.code} · ${(ragRun.err || ragRun.out).slice(0, 200)}`,
    );
    if (selfTest) {
      check(
        String(selfTest.embed?.cache_used ?? "").toLowerCase().startsWith(ragDir.toLowerCase()),
        "and the weights it embedded from are the ones inside this bundle",
        `used: ${selfTest.embed?.cache_used ?? "unnamed"} · offline: ${selfTest.embed?.hf_offline ?? "not set"}`,
      );
      // Named apart from the extract check because the fix sits in a different file: in-process
      // passing while the guarded route dies is a frozen-entry-point question, not a PDF question.
      check(
        Boolean(selfTest.extract?.guarded?.ok),
        "the guarded extractor — a spawn child of a frozen exe — reads the same PDF",
        `in-process ${selfTest.extract?.in_process?.ms ?? "?"} ms · guarded ${selfTest.extract?.guarded?.ms ?? selfTest.extract?.code ?? "?"} ms · ${selfTest.extract?.in_process?.chars ?? 0} characters`,
      );
      check(
        Number.isFinite(selfTest.embed?.width) && selfTest.embed.width === selfTest.embed.expected_width,
        "the vector is the width a collection of this build's model would be created at",
        `${selfTest.embed?.width ?? "none"} against a promised ${selfTest.embed?.expected_width ?? "?"}`,
      );
    }
    rmSync(embedDir, { recursive: true, force: true });
  } else {
    note(
      "this bundle carries no embedder weights — built with -NoRag, so document retrieval is not available in the installed build at all",
    );
  }

  // The dialog doors (ADR-172's folder pick, ADR-191's save-as) — ADR-195's check, and the
  // instrument that row was born to build. The person's fresh VM pressed browse and got the
  // door's refusal sentence: the spec's `excludes` line carried `tkinter` from before that door
  // existed, and an excludes line OUTVOTES the import graph — so no file-level walk and no
  // "the module imports" proof could ever have seen it, and the dev venv's Tk kept every gate
  // blind to it. This asks the frozen executable the one question that matters: can YOU create
  // a Tk root and reach both dialog callables. It withdraws and destroys the root — no window
  // appears on the machine running the probe, and no dialog is ever opened, the same law every
  // scripted tier holds. Unconditional: unlike the rag block above, the doors belong to every
  // build.
  // The throwaway data directory is the rag block's law, not decoration: unset, the sidecar
  // resolves the real default directory, and on a machine whose pre-ADR-090 `AppData\Local\Jarvis`
  // still sits beside it, the rename warning rides into the captured output before the JSON —
  // the exact contamination that made this proof's FIRST package.ps1 take grade a passing
  // mechanism as a failure.
  const pickerDataDir = path.join(ROOT, "data", "portable-probe-picker");
  rmSync(pickerDataDir, { recursive: true, force: true });
  const pickerRun = await ps(
    `$env:MAXIMUS_DATA_DIR="${pickerDataDir}"; & "${SIDECAR}" picker --self-test 2>&1 | Out-String`,
  );
  rmSync(pickerDataDir, { recursive: true, force: true });
  const picker = parseJson(pickerRun.out)?.self_test ?? null;
  check(
    pickerRun.code === 0 && picker !== null && Boolean(picker.ok),
    "the shipped sidecar can open its dialog doors — a real Tk root, both dialog callables, nothing shown",
    picker
      ? `tkinter ${picker.tkinter_version} (Tcl/Tk ${picker.tcl_version}) · folder ${picker.folder_dialog} · save ${picker.save_dialog}`
      : `exit ${pickerRun.code} · ${(pickerRun.err || pickerRun.out).slice(0, 200)}`,
  );

  // The window cannot be read here, but its *destination* can. Tauri decides dev vs prod from
  // the `custom-protocol` feature and not from the profile: built without it, the shell embeds
  // no page at all and navigates to tauri.conf.json's `devUrl`, which on a machine that is not
  // running vite is a "127.0.0.1 refused to connect" screen. Nine packaged builds did exactly
  // that and this probe passed every time, because every check in it reads stdout, a port or a
  // process tree and none looked at the window. So the dev server's port is taken by this probe
  // first: if the shell asks it for a page, the bundle is broken and this says so.
  const devUrl = (() => {
    try {
      return JSON.parse(readFileSync(path.join(ROOT, "app", "src-tauri", "tauri.conf.json"), "utf8"))?.build?.devUrl ?? null;
    } catch {
      return null;
    }
  })();
  let canary = null;
  const canaryHits = [];
  const devTarget = devUrl ? new URL(devUrl) : null;
  if (devTarget) {
    canary = await new Promise((resolve) => {
      const server = http.createServer((request, response) => {
        canaryHits.push(request.url);
        response.writeHead(404, { "content-type": "text/plain" });
        response.end("portable-probe canary: a packaged shell just asked the dev server for its page");
      });
      server.once("error", () => resolve(null));
      server.listen(Number(devTarget.port), devTarget.hostname === "localhost" ? "127.0.0.1" : devTarget.hostname, () => resolve(server));
    });
  }

  section("the manual, asked of the bundled sidecar");
  // The window draws the help chip because the *process* declared a `help` capability, and the
  // process declares one because it found `help\index.html` beside its own executable (ADR-059). The
  // directory walk above proves the files travelled; it cannot prove the frozen build looks where
  // they are — `helppages.help_roots()` resolves from `sys.executable` in a bundle and from
  // `__file__` in a source tree, and getting the first of those wrong is a bundle with eleven correct
  // pages and no button. So the question goes to the shipped executable, on a port of its own,
  // against a throwaway data directory.
  //
  // Then the button itself: `{ type: "help.open" }`, no argument, answered on the bus rather than as
  // a reply — `help.opened` with the path handed to the operating system, or `help.refused` with the
  // reason. Either frame is a pass and silence is the failure, because the banner over the
  // conversation is drawn from exactly those two and from nothing else. This is the sentence ADR-059
  // signed without: "the help button clicked in a live window … none of them has been driven by a
  // hand". A browser window may appear on this machine while this runs. That is the feature, not a
  // side effect to suppress — and it is why the check asserts a frame naming a path rather than a
  // window nobody here can see.
  const helpRunDir = path.join(ROOT, "data", "portable-probe-help");
  rmSync(helpRunDir, { recursive: true, force: true });
  const helper = spawn(SIDECAR, ["serve", "--port", "0"], {
    cwd: STAGE,
    stdio: ["ignore", "pipe", "pipe"],
    env: { ...process.env, MAXIMUS_DATA_DIR: helpRunDir },
  });
  // Registered with the cleanup at the end of the file, so a `kill` that does not take leaves a
  // named process the probe removes rather than an orphan nobody attributed.
  seenPids.add(helper.pid);
  let helpHello = null;
  let helpFrame = null;
  try {
    const handshake = await sidecarHandshake(helper);
    const socket = new WebSocket(`ws://127.0.0.1:${handshake.port}/ws?ticket=${await sessionTicket(handshake.port, handshake.token)}`);
    await new Promise((resolve, reject) => {
      socket.addEventListener("open", resolve, { once: true });
      socket.addEventListener("error", () => reject(new Error("the websocket to the bundled sidecar failed")), { once: true });
    });
    helpHello = (await frameOfType(socket, "session.hello"))?.payload ?? null;
    socket.send(JSON.stringify({ type: "help.open" }));
    helpFrame = await frameOfType(socket, (name) => name === "help.opened" || name === "help.refused");
    socket.close();
  } catch (error) {
    note("the bundled sidecar could not be asked about its help", error instanceof Error ? error.message : String(error));
  } finally {
    helper.kill();
    // Retried, and not required. The killed sidecar can still hold its data directory for a moment,
    // and Windows refuses to remove a directory a live handle points at: the first run of this
    // section threw EPERM out of the `finally`, which took the rest of the probe down with it — a
    // throwaway directory left behind is untidy, a probe that stops halfway is not a measurement.
    try {
      rmSync(helpRunDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
    } catch {
      note("the help check's throwaway data directory was still held when this section ended", helpRunDir);
    }
  }
  check(
    Array.isArray(helpHello?.capabilities) && helpHello.capabilities.includes("help"),
    "the bundled sidecar declares the capability that draws the help button",
    `capabilities: ${(helpHello?.capabilities ?? []).join(", ") || "no session.hello frame"}`,
  );
  check(
    helpFrame?.type === "help.opened" || helpFrame?.type === "help.refused",
    "and the help command answers with a frame instead of silence",
    helpFrame
      ? `${helpFrame.type} · ${String(helpFrame.payload?.path ?? helpFrame.payload?.reason ?? "").slice(0, 140)}`
      : "neither help.opened nor help.refused within 10s",
  );
  if (helpFrame?.type === "help.opened") {
    const handed = String(helpFrame.payload?.path ?? "");
    const inside = path.join(STAGE, "maximus-backend", "help").toLowerCase();
    check(
      handed.toLowerCase().startsWith(inside) && handed.toLowerCase().endsWith("index.html"),
      "the file it handed the operating system is this bundle's own index page",
      handed,
    );
  } else if (helpFrame) {
    // A refusal is a real outcome on a machine with nothing associated with .html, and the window
    // would show its reason in the banner. Reported, not failed: this probe is not the place to
    // decide what a stranger's file associations should be.
    note("the handover was refused here — the window would print this reason in its banner", String(helpFrame.payload?.reason ?? ""));
  }

  section("launch the staged app the way a user would");
  // cwd is the install directory, not the repository: a packaged app has no repository to
  // fall back on, and a path resolved relative to the wrong cwd would work here and fail there.
  shell = spawn(SHELL, [], {
    cwd: STAGE,
    stdio: ["ignore", "pipe", "pipe"],
    env: {
      ...process.env,
      MAXIMUS_DATA_DIR: DATA_DIR,
      // A WebView2 profile of its own, for exactly the reason the data directory has one.
      // WebView2 names that folder after the app identifier (`main.rs`, `WEBVIEW_PROFILE`), not
      // after `MAXIMUS_DATA_DIR`, so until now this probe wrote into the same
      // `%LOCALAPPDATA%\dev.maximus.desktop\EBWebView` the person's own window uses. Measured on
      // 2026-11-09 against this staged bundle with the dev window up: the second shell fails at
      // tauri's setup hook with `failed to create webview: WebView2 error 0x8007139F` ("the group
      // or resource is not in the correct state") and exits 101, which is what made this tier
      // flaky for a day and what this line removes. A fresh profile is also the state a first
      // install is in, so the launch check now measures a bundle opening its own window rather
      // than arguing with an already-open one.
      WEBVIEW2_USER_DATA_FOLDER: path.join(DATA_DIR, "EBWebView"),
    },
  });
  shell.stderr.on("data", (chunk) => (shellOutput.stderr += chunk.toString()));
  shell.stdout.on("data", (chunk) => (shellOutput.stdout += chunk.toString()));
  const reported = handshakes(shell.stderr);
  if (process.env.MAXIMUS_PROBE_VERBOSE) shell.stderr.on("data", (chunk) => process.stderr.write(`  | ${chunk}`));

  let launch = null;
  try {
    launch = await reported.next(120_000);
  } catch {
    /* reported below */
  }
  // A silent 120 s was the whole of the reporting, and it cost a diagnosis: the shell's own panic
  // (a WebView2 refusal, see above) had been captured two lines up and never printed. What it said
  // is now the failure detail.
  const lastWords = shellOutput.stderr.split("\n").filter((line) => line.trim() !== "").slice(-3).join(" · ");
  check(
    launch !== null,
    "the shell started a backend and reported its endpoint",
    launch?.line ?? (lastWords ? `no launch line within 120s — the shell said: ${lastWords}` : "no launch line within 120s, and it printed nothing on stderr"),
  );
  if (!launch) throw new Error("no backend launch line — nothing further in this probe can be measured");

  check(await listening(launch.port), "something is listening on the port it published", `port ${launch.port}`);
  check(
    launch.version !== "unknown" && /^\d+\.\d+/.test(launch.version),
    "the backend names a version, so it is this build's code and not a stray interpreter",
    `version ${launch.version}, protocol v${launch.protocol}`,
  );

  // A window, without a debugger: a release build compiles remote debugging out, so the
  // strongest thing available is the WebView2 process tree the shell started. It proves a
  // webview was created for this app; it does not prove the page rendered, and the checks
  // that do that run against a debug build in webview-probe.mjs.
  const webviews = await processes("msedgewebview2.exe");
  const webviewPids = new Set(webviews.map((entry) => entry.pid));
  const reachable = (pid, depth = 0) => {
    if (pid === shell.pid || depth > 3) return pid === shell.pid;
    const parent = webviews.find((entry) => entry.pid === pid)?.ppid;
    return parent !== undefined && reachable(parent, depth + 1);
  };
  const oursWebviews = webviews.filter((entry) => reachable(entry.pid));
  check(
    oursWebviews.length > 0,
    "the shell started a WebView2 tree of its own",
    `${oursWebviews.length} webview process(es) under pid ${shell.pid}`,
  );
  for (const entry of oursWebviews) seenPids.add(entry.pid);

  // The page itself is still unmeasurable in a release build — but a webview tree that loaded
  // the dev server and a webview tree that loaded the embedded page looked identical to this
  // probe until now.
  if (canary) {
    await delay(1500);
    canary.close();
    check(
      canaryHits.length === 0,
      "and the window asked the bundle for its page, not the dev server",
      canaryHits.length
        ? `${canaryHits.length} request(s) to ${devUrl}: ${canaryHits.slice(0, 3).join(", ")}`
        : `nothing requested from ${devUrl}`,
    );
  } else {
    note("the window's page source could not be measured", devUrl ? `${devUrl} was already in use` : "no devUrl in tauri.conf.json");
  }

  // The shell names the document it landed on (`main.rs`, `on_page_load`). That is the window
  // being observable from outside without a debugger, and it is the sentence this probe was
  // written without: a webview process tree and a WebView2 error page are indistinguishable in
  // a process list.
  const documentUrl = /maximus: window document (\S+)/.exec(shellOutput.stderr)?.[1] ?? null;
  check(
    documentUrl !== null && !documentUrl.startsWith("http://127.0.0.1") && !documentUrl.startsWith("http://localhost"),
    "the window says which document it loaded, and it is the bundle's own",
    documentUrl ?? "the shell printed no window document line",
  );

  section("the backend is the bundled one, not the repository's");
  // Scoped to this shell's own children on purpose. A machine-wide scan would report an
  // unrelated run as an orphan of this one, and the cleanup below would kill it.
  const bundled = await processes("maximus-backend.exe");
  const ours = bundled.filter((entry) => entry.ppid === shell.pid);
  for (const entry of ours) seenPids.add(entry.pid);
  check(ours.length === 1, "exactly one bundled sidecar, started by this shell", ours.map((e) => `pid ${e.pid}`).join(", ") || `none with parent ${shell.pid}`);
  const inside = ours.filter((entry) => entry.exe.toLowerCase().startsWith(STAGE.toLowerCase()));
  check(
    inside.length === ours.length && ours.length > 0,
    "and its executable is inside the staged directory",
    ours.map((e) => e.exe || "(path not reported)").join(", "),
  );
  const venvChildren = await processes("python.exe");
  const fromRepo = venvChildren.filter((entry) => entry.ppid === shell.pid);
  check(
    fromRepo.length === 0,
    "the shell did not fall back to a Python from the repository",
    fromRepo.map((e) => `pid ${e.pid} ← ${e.exe}`).join(", ") || "no python.exe child of the shell",
  );

  section("packaging did not loosen the endpoint");
  // `/api/status` is the one deliberately public surface (the doctor and the UI's first probe
  // read it before they have a token), so the claim about it is "answers, and says nothing
  // secret". The authenticated door is `POST /api/session`: that is where a missing or wrong
  // token has to be refused. Getting these two endpoints mixed up is how a probe reports a
  // security failure that is really its own bug — it did, on its first run here.
  const status = await fetch(`http://127.0.0.1:${launch.port}/api/status`).catch(() => null);
  const statusBody = status ? await status.text().catch(() => "") : "";
  check(status?.ok && statusBody.includes("maximus"), "the public status endpoint still answers", status ? `HTTP ${status.status}` : "no HTTP response at all");
  check(
    status !== null && /\b[0-9a-f]{64}\b/.test(statusBody) === false,
    "and says nothing that looks like a credential",
    `${statusBody.length} bytes`,
  );
  const noAuth = await fetch(`http://127.0.0.1:${launch.port}/api/session`, { method: "POST" }).catch(() => null);
  check(
    noAuth !== null && (noAuth.status === 401 || noAuth.status === 403),
    "a session request with no token is refused",
    noAuth ? `HTTP ${noAuth.status}` : "no HTTP response at all",
  );
  const wrong = await fetch(`http://127.0.0.1:${launch.port}/api/session`, {
    method: "POST",
    headers: { Authorization: "Bearer " + "0".repeat(64) },
  }).catch(() => null);
  check(wrong?.status === 401, "and a wrong token is refused", wrong ? `HTTP ${wrong.status}` : "no HTTP response");

  // The token travels on the sidecar's stdout, which the shell reads and never repeats. A
  // leak here would be a packaged build handing the local IPC credential to anyone reading
  // the console it was launched from.
  const leaked = /\b[0-9a-f]{64}\b/.exec(shellOutput.stderr + shellOutput.stdout);
  check(leaked === null, "the shell never printed a session token", leaked ? `found ${leaked[0].slice(0, 8)}…` : "");

  section("the frozen backend works at runtime, not just at import time");
  let written = [];
  for (let i = 0; i < 20 && written.length === 0; i += 1) {
    await delay(500);
    written = existsSync(DATA_DIR) ? readdirSync(DATA_DIR) : [];
  }
  check(written.includes("maximus.db"), "it opened its SQLite store in the data directory it was given", written.join(", "));
  check(written.includes("logs"), "and its log directory", path.relative(ROOT, path.join(DATA_DIR, "logs")));
  // The packaged default is %LOCALAPPDATA%\Maximus. That store probably exists and is the
  // user's, so the claim is that this run did not move it. A second Maximus running at the
  // same time would move it too, and this check would say so — which is the honest reading.
  const realStoreAfter = mtime(realStore);
  check(
    realStoreAfter === realStoreBefore,
    "and it left the real per-user store at the packaged default untouched",
    realStoreBefore === null
      ? `nothing at ${realStore} before or after`
      : `${realStore} mtime unchanged at ${new Date(realStoreBefore).toISOString()}`,
  );

  section("kill the shell: nothing may be left listening");
  const oursBefore = [...seenPids];
  await killProcess(shell.pid);
  shell = null;

  let cleared = false;
  let left = [];
  for (let i = 0; i < 40; i += 1) {
    left = (await processes("maximus-backend.exe")).filter((entry) => seenPids.has(entry.pid));
    if (left.length === 0) {
      cleared = true;
      break;
    }
    await delay(250);
  }
  check(cleared, "no bundled backend of this run outlived the shell", left.map((e) => `pid ${e.pid}`).join(", ") || `none of ${oursBefore.join(", ")}`);
  const stillListening = [];
  for (const port of reported.ports()) if (await listening(port)) stillListening.push(port);
  check(stillListening.length === 0, "and no port from this run is still held", stillListening.join(", ") || `ports ${reported.ports().join(", ")} released`);
  section("the staged skill fetcher, run by the staged node");
  // Behind no switch, unlike the browser tooling below: the Skills panel offers a search of the
  // public skill index on every build, and it decides whether to offer it by finding this entry
  // point at launch (`maximus/skills/downloads.py::_entry_candidates`). So a bundle without it is a
  // packaging failure rather than a build variant, and it is checked as one.
  //
  // Three claims, and none of them answered by a directory listing alone: that the bundle carries a
  // node at all, that the fetcher sits at the address the backend looks at — the staging here and the
  // reading there share no constant — and that it *runs* under the node staged beside it. Only
  // `--version` is asked of it: a search reaches the network, and this probe measures the directory
  // rather than using it.
  const TOOLS = path.join(STAGE, "tools");
  const STAGED_NODE = path.join(TOOLS, "node.exe");
  const SKILL_ENTRY = path.join(TOOLS, "node_modules", "skills", "bin", "cli.mjs");
  check(
    existsSync(STAGED_NODE),
    "the bundle carries its own node, which everything under tools\\ runs on",
    existsSync(TOOLS) ? path.relative(STAGE, STAGED_NODE) : "no tools\\ directory at all",
  );
  check(
    existsSync(SKILL_ENTRY),
    "the skill fetcher is at the address the backend looks at",
    path.relative(STAGE, SKILL_ENTRY),
  );
  if (existsSync(STAGED_NODE) && existsSync(SKILL_ENTRY)) {
    const fetcher = await runProgram(STAGED_NODE, [SKILL_ENTRY, "--version"], TOOLS, 60_000);
    check(
      fetcher.code === 0,
      "and the staged fetcher runs under the staged node",
      (fetcher.out || fetcher.err).trim() || `exit ${fetcher.code}`,
    );
  }

  // The uv that the tool panel's uv-type bundle installs start on (ADR-154). It is staged on
  // **every** build — there is no `-NoUv` — so its absence is a packaging failure here too, not a
  // build variant. Three facts, same shape as node's above: that it sits in the layout
  // `maximus\mcp\bundles.py::find_uv` reads (`tools\uv\uv.exe`, staging here and reading there
  // share no constant), that `uv --version` answers — only `--version`, because this probe
  // measures the stage and no probe starts a tool server out of it — and that both licence texts
  // and a note naming where the bytes came from travel beside it: uv is dual-licensed, and
  // `scripts\fetch-uv.ps1` is the only thing that fills this directory.
  const UV_DIR = path.join(TOOLS, "uv");
  const STAGED_UV = path.join(UV_DIR, "uv.exe");
  check(
    existsSync(STAGED_UV),
    "the bundle carries its own uv, at the address the bundle-installer module reads",
    existsSync(UV_DIR) ? path.relative(STAGE, STAGED_UV) : "no tools\\uv directory at all",
  );
  if (existsSync(STAGED_UV)) {
    const uvRun = await runProgram(STAGED_UV, ["--version"], UV_DIR, 30_000);
    const uvBanner = (uvRun.out.match(/uv \d[^\r\n]*/) ?? [""])[0].trim();
    check(
      uvRun.code === 0 && uvBanner !== "",
      "and the staged uv runs — the same exe a uv-type bundle row is launched with",
      uvBanner || `exit ${uvRun.code} · ${(uvRun.err || uvRun.out).trim().slice(0, 120)}`,
    );
    const uvDocs = ["LICENSE-APACHE", "LICENSE-MIT", "PROVENANCE.txt"].filter((name) =>
      existsSync(path.join(UV_DIR, name)),
    );
    check(
      uvDocs.length === 3,
      "the bundled uv travels with both licence texts and a note naming its byte source",
      uvDocs.join(" · ") || "none of the three is in tools\\uv",
    );
  }

  // The bundle this build ships with inside itself (ADR-159). Staged on **every** build, no
  // switch, so its absence is a packaging failure like uv's above — but the claims here are only
  // about placement, and that restraint is deliberate: uv is this project's own build tool and a
  // `--version` of it is safe to ask, while the exe inside this archive is somebody else's mail
  // server, and this probe does not run it any more than the packaging recipe does. The digest
  // claim is made *live* instead, further down, where this probe's own throwaway first start
  // either unpacked the tree or did not: the product checks the hash against its own pin there,
  // and all this probe has to do is ask whether that check passed.
  const COR_DIR = path.join(TOOLS, "mcp_bundles");
  check(
    existsSync(path.join(COR_DIR, "corresync_0.9.4.mcpb")),
    "the bundle carries the Corresync archive, at the address the shipped-bundle pin reads",
    existsSync(COR_DIR)
      ? path.relative(STAGE, path.join(COR_DIR, "corresync_0.9.4.mcpb"))
      : "no tools\\mcp_bundles directory at all",
  );
  check(
    existsSync(path.join(COR_DIR, "PROVENANCE.txt")),
    "and the unsigned third-party binary shipped by default travels with a note naming its byte source",
    path.relative(STAGE, path.join(COR_DIR, "PROVENANCE.txt")),
  );

  section("the staged browser tooling, driven by the staged node");
  // A `-Browser` bundle carries a Playwright MCP server and the Playwright CLI into that same
  // `tools/`. Two claims matter about that directory, and neither is answered by its existence:
  // that the copied entry points *run* under the copied node (a package copied without one of its
  // files, or a node that cannot find its own packages, both look complete in a directory
  // listing), and that the server can actually drive a page with nothing downloaded and nothing
  // fetched. The page is a `data:` URL on purpose: no network, and no repository file the
  // browser could be reading instead of proving it can render at all.
  const MCP_ENTRY = path.join(TOOLS, "node_modules", "@playwright", "mcp", "cli.js");
  const CLI_ENTRY = path.join(TOOLS, "node_modules", "@playwright", "cli", "playwright-cli.js");
  // What decides this is not `tools\` — every build carries that now, holding the skill fetcher
  // checked above and the node that runs it. The Playwright packages themselves are the honest test:
  // a `-Browser` build that lost one of its two entry points still has the directory, and still gets
  // the FAIL below.
  const playwrightStaged = existsSync(path.join(TOOLS, "node_modules", "@playwright"));
  if (!playwrightStaged) {
    // Absent is the build's answer, not a failure: `-Browser` is opt-in because it adds ~20 MB of
    // packages on top of the node the fetcher above already needed. Recorded as a note so a run
    // without it still reads honestly.
    note(
      "no Playwright packages under tools\\ — this bundle was built without -Browser, so no browser " +
        "tool server is offered and the checks below were not run",
    );
  } else {
    armWatchdog(300);
    check(existsSync(MCP_ENTRY), "the staged server entry point is where discovery looks for it", path.relative(STAGE, MCP_ENTRY));
    check(existsSync(CLI_ENTRY), "and so is the staged CLI", path.relative(STAGE, CLI_ENTRY));
    if (existsSync(MCP_ENTRY) && existsSync(CLI_ENTRY)) {
      for (const [label, entry] of [["playwright-mcp", MCP_ENTRY], ["playwright-cli", CLI_ENTRY]]) {
        const run = await runProgram(STAGED_NODE, [entry, "--version"], TOOLS, 60_000);
        check(run.code === 0, `the staged ${label} runs under the staged node`, run.out || run.err);
      }

      // The browser tier of the permission table is keyed on 25 names, and since 2026-10-31 the
      // capture that recorded them is a tracked fixture (`fixtures\mcp-captures\playwright-<pin>.json`,
      // written by `scripts\mcp-capture.py`). Before that this section asserted `>= 20` names and two
      // of them by hand, which is a check that passes when a server grows three tools nobody read.
      // Two things get compared here: the staged server's tool list against the capture, and the
      // staged package's own version against the capture's pin — because a bundle that ships a
      // different `@playwright/mcp` than the one the table was written against is shipping a policy
      // nobody measured, and only the bundle knows which one it has.
      const captureDir = path.join(ROOT, "fixtures", "mcp-captures");
      const captureFiles = existsSync(captureDir)
        ? readdirSync(captureDir).filter((entry) => /^playwright-.+\.json$/.test(entry))
        : [];
      let browserExpected = null;
      let browserPin = "unknown";
      if (captureFiles.length !== 1) {
        check(
          false,
          `exactly one committed browser capture sits in ${path.relative(ROOT, captureDir)}`,
          `found ${captureFiles.length ? captureFiles.join(", ") : "none"} — regenerate with scripts\\mcp-capture.py`,
        );
      } else {
        try {
          const capture = JSON.parse(readFileSync(path.join(captureDir, captureFiles[0]), "utf8"));
          browserExpected = (capture.tools ?? []).map((tool) => tool.name).sort();
          browserPin = String(capture.pin ?? "unknown");
          check(
            browserExpected.length > 0 && browserPin !== "unknown",
            `the committed browser capture at ${captureFiles[0]} names a pin and its tools`,
            `${browserExpected.length} tools, pin ${browserPin}`,
          );
        } catch (error) {
          check(
            false,
            `the committed browser capture ${captureFiles[0]} is readable`,
            `${error instanceof Error ? error.message : error} — regenerate it with scripts\\mcp-capture.py`,
          );
        }
      }

      const marker = `maximus-portable-${Date.now()}`;
      const outputDir = path.join(DATA_DIR, "browser-output");
      const session = await mcpSession(STAGED_NODE, [
        MCP_ENTRY,
        // The flags Maximus itself passes (measured against the server's --help: it is headed by
        // default, so --headless is the opt-out, and --isolated keeps no profile behind).
        "--headless",
        "--isolated",
        "--output-dir",
        outputDir,
      ]);
      try {
        const init = await session.call("initialize", {
          protocolVersion: "2025-06-18",
          capabilities: {},
          clientInfo: { name: "maximus-portable-probe", version: "0" },
        });
        check(
          Boolean(init?.serverInfo?.name) && Boolean(init?.protocolVersion),
          "the staged server answers the MCP handshake",
          `${init?.serverInfo?.name} ${init?.serverInfo?.version ?? "?"} · protocol ${init?.protocolVersion}`,
        );
        await session.notify("notifications/initialized", {});
        const listed = await session.call("tools/list", {});
        const names = (listed?.tools ?? []).map((tool) => tool.name);
        if (browserExpected) {
          check(
            names.length === browserExpected.length &&
              names.slice().sort().join(",") === browserExpected.join(","),
            `and offers the ${browserExpected.length} browser tools the permission table was written against`,
            `${names.length} tools against the committed capture at pin ${browserPin}`,
          );
        }
        // The pin in the capture's file name is a claim until the bundle says what it carries, and
        // only this probe reads the bundle. A staged `@playwright/mcp` that has moved off that pin
        // means the 25 effects in `mcp\registry.py` describe a server this build is not shipping.
        let stagedVersion = "";
        try {
          const pkg = path.join(TOOLS, "node_modules", "@playwright", "mcp", "package.json");
          stagedVersion = String(JSON.parse(readFileSync(pkg, "utf8")).version ?? "");
        } catch {
          stagedVersion = "";
        }
        check(
          stagedVersion !== "" && stagedVersion === browserPin,
          "the staged browser server is the version that capture was taken from",
          `staged @playwright/mcp ${stagedVersion || "no readable package.json"} · capture pin ${browserPin}`,
        );

        const page = `data:text/plain,${marker}`;
        const navigated = await session.call("tools/call", {
          name: "browser_navigate",
          arguments: { url: page },
        });
        check(navigated?.isError !== true, "a page loads in the staged server, offline", navigated?.content?.[0]?.text?.slice(0, 120) ?? "no content");
        const snapshot = await session.call("tools/call", { name: "browser_snapshot", arguments: {} });
        const text = (snapshot?.content ?? []).map((part) => part.text ?? "").join("\n");
        check(
          snapshot?.isError !== true && text.includes(marker),
          "and what it rendered is readable back as text",
          `${text.length} bytes of snapshot`,
        );
        await session.call("tools/call", { name: "browser_close", arguments: {} }).catch(() => null);
      } catch (error) {
        check(false, "the staged MCP server drove a page end to end", error instanceof Error ? error.message : String(error));
      } finally {
        await session.close();
      }

      // The CLI is the person's own headless tool, and it keeps a session daemon between calls,
      // so it gets its own working directory (it writes `.playwright-cli\page-*.yml` into the cwd)
      // and a clean-up at the end. Measured on 2026-10-15 against 0.1.22: `open` prints
      // "Browser `default` opened with pid …", `snapshot` prints the page as YAML, and `list`
      // reports `browser-type: chrome`, `user-data-dir: <in-memory>`, `headed: false`.
      const cliDir = path.join(DATA_DIR, "cli-work");
      for (const [label, args, expected] of [
        ["open", [CLI_ENTRY, "open", `data:text/plain,${marker}-cli`], "opened"],
        ["snapshot", [CLI_ENTRY, "snapshot"], marker],
      ]) {
        const run = await runProgram(STAGED_NODE, args, cliDir, 120_000);
        check(
          run.code === 0 && run.out.includes(expected),
          `the staged CLI runs a headless job (${label})`,
          run.out.replace(/\s+/g, " ").slice(0, 140) || run.err.replace(/\s+/g, " ").slice(0, 140),
        );
      }
      const sessions = await runProgram(STAGED_NODE, [CLI_ENTRY, "list"], cliDir, 60_000);
      check(
        sessions.out.includes("headed: false"),
        "and the session it opened is headless, which is what the CLI half is for",
        sessions.out.replace(/\s+/g, " ").slice(0, 160),
      );
      note(`the CLI picked ${/browser-type: (\S+)/.exec(sessions.out)?.[1] ?? "an unknown browser"}; a staged ms-playwright build is for a machine that has none`);
      await runProgram(STAGED_NODE, [CLI_ENTRY, "close"], cliDir, 60_000);
      await runProgram(STAGED_NODE, [CLI_ENTRY, "kill-all"], cliDir, 60_000);
    }
  }

  // ------------------------------------------------ the tool servers this build ships with
  // Two rows now: `windows-mcp` and (ADR-159) `corresync`, one written from a static default and
  // one unpacked from a bundle. The static one is written into `mcp_servers.json` on a first run,
  // switched
  // off (ADR-095). Three claims about that, and none of them is answered by the directory
  // existing: that the row the running backend actually wrote names an interpreter inside this
  // bundle rather than a `uvx` nobody has installed; that the server answers the MCP handshake
  // out of the copied environment with no network and no package manager; and that the desktop
  // server's tool list is still the 21 names the permission table was written against — which is
  // the question the pinned environment raises, because holding `mcp` at 1.30.0 drags `fastmcp`
  // down to 3.4.11, and a tool list that moved would move the policy.
  //
  // (The third shipped row, `google-search`, left the product on 2026-11-14 — ADR-183. Its
  // handshake, its 38-tool classification sweep and its wrapper check went with it, and so did
  // the sentence that said what probing it would have cost.)
  //
  // No tool on either server is *called* here. The desktop server's tools move the real mouse and
  // keyboard of whoever is running the probe. Handshake and `tools/list` is the whole of what this
  // can measure without doing something the person did not ask for.
  const MCP_PYTHON = path.join(TOOLS, "mcp", "python", "python.exe");
  const SERVERS_FILE = path.join(DATA_DIR, "mcp_servers.json");
  // The expected desktop list is a committed fixture under `fixtures\mcp-captures\`, written by
  // `scripts\mcp-capture.py` and named after the package version it was taken from. It used to be
  // `data\mcp-probe\windows-mcp-0.8.8.json`, which `.gitignore` line 48 ignores wholesale: the
  // release probe was comparing a bundled server against an untracked local file a fresh clone
  // does not have, and a missing file threw out of this branch instead of reporting a failure.
  const DESKTOP_CAPTURE = path.join(ROOT, "fixtures", "mcp-captures", "windows-mcp-0.8.8.json");
  if (!existsSync(SERVERS_FILE)) {
    check(false, "the running backend wrote the tool-server row it defines for itself", `no ${path.relative(ROOT, SERVERS_FILE)} after the sidecar started`);
  } else {
    const seeded = JSON.parse(readFileSync(SERVERS_FILE, "utf8")).servers ?? {};
    check(
      Object.keys(seeded).includes("windows-mcp"),
      "the running backend wrote the tool-server row it defines for itself",
      Object.keys(seeded).sort().join(", "),
    );
    check(
      Object.keys(seeded).includes("google-search") === false,
      "and it writes no search row, because this build ships none (ADR-183)",
      `the seeded names are ${Object.keys(seeded).sort().join(", ")}`,
    );
    check(
      seeded["windows-mcp"]?.enabled === false,
      "and the shipped row is switched off, so nothing reaches the desktop before anyone asks",
      `windows-mcp ${seeded["windows-mcp"]?.enabled}`,
    );

    // The third row, through the door ADR-159 opened. The two above come from static definitions
    // in `own.py`; this one came from an archive, and this very start of this very sidecar is the
    // proof: with the data directory wiped at the top of the run, the running frozen backend found
    // `tools\mcp_bundles\corresync_0.9.4.mcpb`, hashed it against the digest pinned in its own
    // code, unpacked it through `install_bundle` into this throwaway tree, and wrote the row from
    // the manifest. So the claims below are about that whole chain, and none of them can pass
    // without the one before it: a drifted digest stops the unpack, and a missing row stops the
    // rest. And the launch line the row names is *read* by this probe, never run by it. Since
    // ADR-198 the row is seeded switched ON, so the frozen backend that seeded it does start the
    // server through its own discovery — that is the backend behaving as shipped, not the probe
    // touching corr.exe: this file's own hands stay off the binary.
    const corRow = seeded["corresync"] ?? {};
    const corTree = path.join(DATA_DIR, "mcp_bundles", "corresync@0.9.4");
    check(
      Object.keys(seeded).includes("corresync"),
      "the running backend also seeded a corresync row, unpacked from the archive this build carries",
      Object.keys(seeded).sort().join(", "),
    );
    check(
      corRow.enabled === true,
      "and the mail server it seeds is switched on from the first launch (ADR-198): its tools " +
        "ship classified with it, and with no mail account configured there is still nobody's " +
        "mail for it to read",
      `corresync ${corRow.enabled}`,
    );
    const corWindows = path.join(corTree, "server", "windows");
    const corExe = existsSync(corWindows)
      ? readdirSync(corWindows)
          .map((arch) => path.join(corWindows, arch, "corr.exe"))
          .find((exe) => existsSync(exe))
      : undefined;
    const corLaunch = path.join(corTree, "server", "launch.cmd");
    check(
      existsSync(path.join(corTree, "manifest.json")) && existsSync(corLaunch) && corExe !== undefined,
      "and the archive came out whole on the other side: manifest, launcher and binary in the tree",
      existsSync(corTree)
        ? readdirSync(corTree).join(", ")
        : `no ${path.relative(ROOT, corTree)} after the first run - the digest check or the unpack stopped`,
    );
    const systemCmd = path.resolve(process.env.SystemRoot ?? "C:\\Windows", "System32", "cmd.exe");
    check(
      String(corRow.command).toLowerCase() === systemCmd.toLowerCase() &&
        corRow.args?.[0] === "/d" && corRow.args?.[1] === "/s" && corRow.args?.[2] === "/c" &&
        String(corRow.args?.[3] ?? "").toLowerCase() === corLaunch.toLowerCase(),
      "and the row names the OS launcher with the tree's own launch script - resolved, never run here",
      `${corRow.command} ${(corRow.args ?? []).join(" ")}`.trim().slice(0, 160) || "the row carries no launch line",
    );
    check(
      String(corRow.note ?? "").includes("shipped default") && String(corRow.note ?? "").includes("unsigned"),
      "and the row is honest about what it is: a shipped default, unsigned",
      String(corRow.note ?? "").slice(0, 120) || "the row carries no note",
    );
    if (!existsSync(MCP_PYTHON)) {
      note(
        "no Python environment under tools\\mcp — this bundle was built without -McpTools, so the " +
          "shipped row names uvx and no server was started here",
      );
      check(
        seeded["windows-mcp"]?.command === "uvx",
        "and without a bundled environment the row falls back to the uvx line it has always had",
        String(seeded["windows-mcp"]?.command),
      );
    } else {
      armWatchdog(300);
      check(
        seeded["windows-mcp"]?.command === MCP_PYTHON,
        "with a bundled environment, the shipped row names the interpreter inside this bundle",
        path.relative(STAGE, MCP_PYTHON),
      );
      const version = await runProgram(MCP_PYTHON, ["-I", "-c", "import sys; print(sys.version)"], TOOLS, 60_000);
      check(
        version.code === 0 && /^\s*3\.14\./.test(version.out),
        "and that interpreter is a CPython 3.14, which is what windows-mcp 0.8.8 requires",
        version.out.replace(/\s+/g, " ").slice(0, 90) || version.err.slice(0, 120),
      );
      for (const wrapper of ["windows-mcp.cmd"]) {
        check(existsSync(path.join(TOOLS, wrapper)), `tools\\${wrapper} starts the same row from a terminal`, "");
      }

      // The notices file has to describe the environment this bundle carries, and the only way to
      // know that from outside is to count both sides. Measured on 2026-10-27: the first
      // `-McpTools` builds shipped 114 distributions and 645 MB under `tools\mcp\python` while
      // `THIRD-PARTY-NOTICES.md` named none of them — the generator read `backend\.venv`, and that
      // interpreter cannot see this one. MIT, BSD and ISC require the licence *text* to travel with
      // the software, so a distribution in the bundle with no entry in the bundle's notices file is
      // a licence that did not travel. The count comes from the file's own machine block, which is
      // the half the About panel reads: if the number is wrong here, it is wrong in the panel too.
      const stagedSite = path.join(TOOLS, "mcp", "python", "Lib", "site-packages");
      const stagedDists = existsSync(stagedSite)
        ? readdirSync(stagedSite).filter((entry) => entry.endsWith(".dist-info")).length
        : 0;
      let claimedMcp = -1;
      try {
        // `\r?\n`, not `\n`: the generator writes this file in Python text mode, which means CRLF
        // on Windows, and a pattern anchored on a bare newline matches nothing — the same trap the
        // fence scan above names. Matching nothing here would read as "the block claims nothing",
        // which is exactly the failure this check exists to catch.
        const block = notices.match(/```json\r?\n([\s\S]*?)\r?\n```/);
        claimedMcp = Number(JSON.parse(block ? block[1] : "{}")?.counts?.mcp_python ?? -1);
      } catch {
        claimedMcp = -1;
      }
      check(
        stagedDists > 0 && claimedMcp === stagedDists,
        "the notices file carries an entry for every distribution staged under tools\\mcp",
        `${stagedDists.toLocaleString("en-US")} staged under tools\\mcp\\python · ` +
          (claimedMcp === -1
            ? "the notices block names no mcp_python count at all"
            : `${claimedMcp.toLocaleString("en-US")} claimed`),
      );

      // Every name the classification table has a policy for has to be one the bundled server
      // actually offers. The table writes this server's names bare (`"Screenshot": "read-only"`),
      // scoped keys carry a colon and belong to other servers, and a tool the pinned version
      // stopped advertising would otherwise be a policy pointing at nothing. (The scoped
      // `google-search:` block this check used to read — 38 names and their sentence cards — left
      // with the server itself on 2026-11-14, ADR-183; the law it enforced did not.)
      const classified = new Set(
        readFileSync(path.join(ROOT, "backend", "maximus", "mcp", "registry.py"), "utf8")
          .split("\n")
          .map(
            (line) =>
              /^\s{4}"([A-Z][A-Za-z0-9_]*)":\s*"(?:read-only|reversible-write|destructive|code-execution)"/.exec(
                line,
              )?.[1],
          )
          .filter(Boolean),
      );
      let desktopExpected = null;
      let capturePin = "unknown";
      try {
        const capture = JSON.parse(readFileSync(DESKTOP_CAPTURE, "utf8"));
        desktopExpected = (capture.tools ?? []).map((tool) => tool.name).sort();
        capturePin = String(capture.pin ?? "unknown");
      } catch (error) {
        check(
          false,
          `the committed desktop capture is readable at ${path.relative(ROOT, DESKTOP_CAPTURE)}`,
          `${error instanceof Error ? error.message : error} — regenerate it with scripts\\mcp-capture.py`,
        );
      }
      for (const [label, args, expected] of [
        ["desktop", ["-m", "windows_mcp", "serve"], desktopExpected],
      ]) {
        const session = mcpSession(MCP_PYTHON, args, path.join(DATA_DIR, "mcp-servers"));
        try {
          const init = await session.call("initialize", {
            protocolVersion: "2025-06-18",
            capabilities: {},
            clientInfo: { name: "maximus-portable-probe", version: "0" },
          });
          check(
            Boolean(init?.serverInfo?.name) && Boolean(init?.protocolVersion),
            `the bundled ${label} server answers the MCP handshake with no network and no uv`,
            `${init?.serverInfo?.name} ${init?.serverInfo?.version ?? "?"} · protocol ${init?.protocolVersion}`,
          );
          await session.notify("notifications/initialized", {});
          const names = ((await session.call("tools/list", {}))?.tools ?? []).map((tool) => tool.name);
          if (expected) {
            check(
              names.length === expected.length && names.slice().sort().join(",") === expected.join(","),
              `and the bundled ${label} server advertises the ${expected.length} tools the permission table was written against`,
              `${names.length} tools against the committed capture at pin ${capturePin} — the pinned ` +
                "environment holds fastmcp 3.4.11, and this is the check that it did not move the list",
            );
            const missing = [...classified].filter((name) => !names.includes(name));
            check(
              classified.size > 0 && missing.length === 0,
              `and every tool the classification table names is one the bundled ${label} server still offers`,
              `${classified.size} classified, ${missing.length} of them absent`,
            );
          }
        } catch (error) {
          check(false, `the bundled ${label} server answered a handshake and listed its tools`, error instanceof Error ? error.message : String(error));
        } finally {
          await session.close();
        }
      }

      // ADR-095's other half, measured on the bytes that ship rather than in pytest. A store
      // written by an earlier build holds `windows-mcp` as `uvx windows-mcp==0.8.8 serve` switched
      // *on*, because that build shipped it on; this build ships it off. The repair that repoints
      // such a row at this bundle's interpreter used to keep the enabled flag — "the switch is
      // yours" — which meant an update started a server that moves the mouse and the keyboard on
      // the strength of a decision an older build made on the person's behalf. Measured on
      // 2026-10-27 in the log of an installed bundle: `mcp: windows-mcp connected (windows-mcp
      // 3.4.11, protocol 2025-11-25, 21 tool(s))`. The rule now re-arms this build's default when
      // the repair is changing what the row runs *and* the earlier default was on while this one is
      // off. Two claims, and only the frozen sidecar can make them about a release: that it applies
      // that rule to the file on disk, and that the process which would have started the server
      // says in its own log that it did not.
      //
      // The row is copied verbatim from SUPERSEDED_DEFAULTS in `backend\maximus\mcp\own.py`.
      // Matching there is by command, arguments and note, with only the enabled flag allowed to
      // differ, so a copy that drifts stops matching and this section fails rather than passing on
      // a row nobody repaired.
      const repairDir = path.join(ROOT, "data", "portable-probe-repair");
      rmSync(repairDir, { recursive: true, force: true });
      mkdirSync(repairDir, { recursive: true });
      writeFileSync(
        path.join(repairDir, "mcp_servers.json"),
        JSON.stringify({
          servers: {
            "windows-mcp": {
              type: "stdio",
              command: "uvx",
              args: ["windows-mcp==0.8.8", "serve"],
              env: {},
              enabled: true,
              note:
                "shipped default: the Windows desktop server (github.com/CursorTouch/Windows-MCP), " +
                "started through uvx at the version measured on this machine. Needs `uv`/`uvx` on " +
                "PATH; switch it off from this panel if this machine has no uv.",
            },
          },
        }),
        "utf8",
      );
      const repairLog = path.join(repairDir, "logs", "maximus.log");
      const repairSidecar = spawn(SIDECAR, ["serve", "--port", "0"], {
        cwd: STAGE,
        stdio: ["ignore", "pipe", "pipe"],
        env: { ...process.env, MAXIMUS_DATA_DIR: repairDir },
      });
      seenPids.add(repairSidecar.pid);
      let repairLines = "";
      try {
        for (let waited = 0; waited < 40_000; waited += 500) {
          await delay(500);
          if (!existsSync(repairLog)) continue;
          repairLines = readFileSync(repairLog, "utf8");
          if (/switched off, so not started: windows-mcp/.test(repairLines)) break;
        }
        const repaired = JSON.parse(readFileSync(path.join(repairDir, "mcp_servers.json"), "utf8")).servers?.["windows-mcp"] ?? {};
        check(
          repaired.enabled === false && repaired.command === MCP_PYTHON,
          "a store holding the row an earlier build shipped switched on comes back repaired and switched off",
          `command ${repaired.command} · enabled ${repaired.enabled}`,
        );
        check(
          /is not one it ships any more/.test(repairLines)
            && /switched off, so not started: windows-mcp/.test(repairLines)
            && !/windows-mcp connected/.test(repairLines),
          "and the shipped sidecar logs the repair and then declines to start the desktop server",
          repairLines
            .split("\n")
            .filter((line) => /windows-mcp/.test(line))
            .slice(-2)
            .join(" · ")
            .replace(/\s+/g, " ")
            .slice(0, 220) || "no windows-mcp line in the log at all",
        );
      } catch (error) {
        check(false, "the shipped sidecar was run against a superseded store", error instanceof Error ? error.message : String(error));
      } finally {
        repairSidecar.kill();
        try {
          rmSync(repairDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
        } catch {
          note("the repair check's throwaway data directory was still held when this section ended", repairDir);
        }
      }
    }
  }
} catch (error) {
  check(false, "the portable probe completed", error instanceof Error ? error.stack ?? error.message : String(error));
} finally {
  clearTimeout(watchdog);
  if (shell) await killProcess(shell.pid);
  for (const entry of await processes("maximus-backend.exe")) {
    if (seenPids.has(entry.pid)) await killProcess(entry.pid);
  }
  await delay(300);
}

note("the release build has no remote-debugging endpoint, so the WebView checks are not run here");
// Which directory these checks just looked at, printed rather than assumed: the same run against
// the staged directory and against what the installer produced, and the report should say which is
// which.
note(`what these ${checks} checks measured: ${STAGE}`);
note("the setup program's wizard, and SmartScreen's answer to an unsigned exe, are not measured here");
console.log(`\n${checks - failures}/${checks} checks passed`);
process.exit(failures === 0 ? 0 : 1);
