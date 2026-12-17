#!/usr/bin/env node
/**
 * End-to-end smoke test: real backend process, real WebSocket, real model.
 *
 * It exercises exactly the path the desktop shell uses — spawn, handshake, token
 * exchange, ticket, streamed turn, cancellation — and exits non-zero if any step is
 * wrong. Run it with `node scripts/smoke.mjs`. Requires Strata to be running; if it is
 * not, the run reports the model as offline and the streaming checks are reported as
 * skipped (`--`), never as passed.
 *
 * Everything asserted here is a property of Maximus. Strata's own slot state is printed
 * but not asserted: the server has one shared slot and other clients (including the
 * agent running this script) legitimately hold it, so a busy reading proves nothing.
 *
 * `--backend <path>` runs the same checks against a built executable (see
 * `backend/packaging/maximus-backend.spec`) rather than against the venv, which is how a
 * bundle gets measured instead of merely produced.
 */

import { spawn, spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const BACKEND = path.join(ROOT, "backend");

let failures = 0;
let checks = 0;

// A smoke test that hangs is worse than one that fails: it looks like a pass.
let stage = "startup";
let watchdog = null;
function armWatchdog() {
  clearTimeout(watchdog);
  watchdog = setTimeout(() => {
    console.log(`\n  FAIL  watchdog: no progress for 150s while in "${stage}"`);
    process.exit(2);
  }, 150_000);
  watchdog.unref();
}
armWatchdog();

const section = (name) => {
  stage = name;
  armWatchdog();
  console.log(`\n${name}`);
};

function check(ok, label, detail = "") {
  checks += 1;
  armWatchdog();
  if (ok) {
    console.log(`  ok    ${label}${detail ? ` — ${detail}` : ""}`);
  } else {
    failures += 1;
    console.log(`  FAIL  ${label}${detail ? ` — ${detail}` : ""}`);
  }
}

/**
 * A promise this run could not measure, printed as `--` and counted apart from a pass.
 *
 * Two sections below call this. They always did, and this file never defined it: either path ended the
 * run with a `ReferenceError` in the top-level catch, which reports a crash where the honest report is
 * "this build carried nothing to stage, so that claim was not measured". Every other probe in this
 * directory has had the helper from the start.
 */
let skipped = 0;
function skip(label) {
  skipped += 1;
  armWatchdog();
  console.log(`  --    ${label}`);
}

// ------------------------------------------------------------------ start backend

const VENV_PYTHON =
  process.platform === "win32"
    ? path.join(BACKEND, ".venv", "Scripts", "python.exe")
    : path.join(BACKEND, ".venv", "bin", "python");
const USE_VENV = existsSync(VENV_PYTHON);

// `node scripts/smoke.mjs --backend dist/sidecar-dir/maximus-backend/maximus-backend.exe` runs every
// check below against a frozen build instead of against the venv — the path scripts/package.ps1
// leaves the onedir output at, and the same folder the portable bundle is staged from. That is the
// whole design of it: the
// handshake, the token exchange, the streamed turn, the cancellation, the replay and the
// orphan scan are the same code paths, so a pass is evidence that the bundle *works* and not
// merely that it was produced. A missing argument is a usage error, not a silent fallback —
// reporting a venv run as a frozen run would be the exact lie this file exists to avoid.
const frozenAt = process.argv.indexOf("--backend");
if (frozenAt !== -1 && !process.argv[frozenAt + 1]) {
  console.error("--backend needs a path to the executable to run");
  process.exit(2);
}
const FROZEN = frozenAt === -1 ? "" : path.resolve(ROOT, process.argv[frozenAt + 1]);
if (FROZEN && !existsSync(FROZEN)) {
  console.error(`no such executable to smoke-test: ${FROZEN}`);
  process.exit(2);
}

// One name for the directory this run writes into, because the settings check below reads a
// file back out of it. Naming it twice — once in the spawn, once as `data/smoke` in the check —
// passed a frozen run against a venv run's overlay file: the check was green while reading a
// file this run never wrote.
const DATA_DIR = path.join(ROOT, "data", FROZEN ? "frozen" : "smoke");

/**
 * Backends still alive after we killed the one we started. A wrapper process leaves an
 * orphaned python.exe behind on Windows — still holding a loopback port and a session
 * token — so "stopping the shell stops the backend" has to be measured, not assumed.
 *
 * Measured against the *tree the run itself started*, not against every `maximus serve` on
 * the machine. A machine-wide scan reports the dev stack's backend as an orphan of a smoke
 * run that never launched it, which is a false failure and hides the real signal.
 */
function processRows() {
  if (process.platform !== "win32") return null;
  const query =
    "Get-CimInstance Win32_Process | " +
    "Select-Object -Property ProcessId,ParentProcessId | ConvertTo-Json -Compress";
  const run = spawnSync("powershell.exe", ["-NoProfile", "-Command", query], { encoding: "utf8" });
  if (run.status !== 0) return null;
  const rows = JSON.parse(run.stdout || "[]");
  return Array.isArray(rows) ? rows : [rows];
}

function descendantsOf(root, rows) {
  const children = new Map();
  for (const row of rows) {
    const siblings = children.get(row.ParentProcessId);
    if (siblings) siblings.push(row.ProcessId);
    else children.set(row.ParentProcessId, [row.ProcessId]);
  }
  const found = [];
  const pending = [...(children.get(root) ?? [])];
  while (pending.length > 0) {
    const pid = pending.pop();
    found.push(pid);
    pending.push(...(children.get(pid) ?? []));
  }
  return found;
}

async function startBackend() {
  // The venv interpreter when present. Never `uv run`: that adds a wrapper whose child
  // survives a kill of the wrapper. Note that the venv's own python.exe is a redirector
  // too — it re-launches the base interpreter, which is the process that binds the port —
  // so the shutdown section below checks the whole tree, not just this pid.
  // No shell, so arguments are never re-parsed.
  const file = FROZEN || (USE_VENV ? VENV_PYTHON : process.platform === "win32" ? "uv.exe" : "uv");
  const args = FROZEN
    ? ["serve", "--port", "0"]
    : USE_VENV
      ? ["-m", "maximus", "serve", "--port", "0"]
      : ["run", "maximus", "serve", "--port", "0"];
  const child = spawn(file, args, {
    // The packaged branch of `sidecar.rs` sets no working directory, so neither does this: a
    // frozen build that only works when launched from `backend/` is a broken bundle, and the
    // probe must not be the thing that hides that.
    cwd: FROZEN ? ROOT : BACKEND,
    stdio: ["ignore", "pipe", "pipe"],
    // A smoke run must not write test turns into the conversation log the packaged app
    // will use for the user's real history (%LOCALAPPDATA%\Maximus).
    env: { ...process.env, MAXIMUS_DATA_DIR: DATA_DIR },
  });

  const stderr = [];
  child.stderr.on("data", (chunk) => stderr.push(chunk.toString()));

  const handshake = await new Promise((resolve, reject) => {
    let buffer = "";
    const timer = setTimeout(() => reject(new Error("no handshake within 30s")), 30_000);
    child.stdout.on("data", (chunk) => {
      buffer += chunk.toString();
      const line = buffer.split("\n").find((l) => l.trim().startsWith("{"));
      if (line) {
        clearTimeout(timer);
        resolve(JSON.parse(line.trim()));
      }
    });
    child.once("exit", (code) =>
      reject(new Error(`backend exited (${code}): ${stderr.join("")}`)),
    );
  });

  return { child, handshake, stderr };
}

// ---------------------------------------------------------------------- session

async function openSession(port, token) {
  const response = await fetch(`http://127.0.0.1:${port}/api/session`, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!response.ok) throw new Error(`session exchange failed: HTTP ${response.status}`);
  return (await response.json()).ticket;
}

function connect(port, ticket, resumeFrom = 0) {
  return new WebSocket(`ws://127.0.0.1:${port}/ws?ticket=${ticket}&resume_from=${resumeFrom}`);
}

// Node's WebSocket is an EventTarget, not an EventEmitter: no .once().
function opened(socket) {
  return new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
}

/**
 * Report how a connection attempt ended. Over a real socket a pre-accept refusal can
 * surface as a close frame *or* as a failed handshake, depending on the server, so the
 * caller asserts "never became usable" rather than a specific code.
 */
function outcomeOf(socket) {
  return new Promise((resolve) => {
    const done = (value) => {
      clearTimeout(timer);
      resolve(value);
    };
    const timer = setTimeout(() => done({ kind: "timeout" }), 8000);
    socket.addEventListener("open", () => done({ kind: "open" }), { once: true });
    socket.addEventListener("close", (close) => done({ kind: "close", code: close.code }), { once: true });
    socket.addEventListener("error", () => done({ kind: "error" }), { once: true });
  });
}

function collect(socket, { until, timeoutMs = 60_000 }) {
  return new Promise((resolve, reject) => {
    const events = [];
    const timer = setTimeout(() => {
      socket.close();
      reject(new Error(`timed out after ${events.length} events: ${events.map((e) => e.type).join(",")}`));
    }, timeoutMs);

    socket.addEventListener("message", (frame) => {
      const event = JSON.parse(frame.data);
      events.push(event);
      if (until(event)) {
        clearTimeout(timer);
        resolve(events);
      }
    });
    socket.addEventListener("error", () => {
      clearTimeout(timer);
      reject(new Error("websocket error"));
    });
  });
}

function collectWindow(socket, ms) {
  return new Promise((resolve) => {
    const events = [];
    socket.addEventListener("message", (frame) => events.push(JSON.parse(frame.data)));
    setTimeout(() => resolve(events), ms);
  });
}

const textOf = (events) =>
  events.filter((e) => e.type === "token.delta").map((e) => e.payload.text).join("");

// ---------------------------------------------------------------------- main

const { child, handshake, stderr } = await startBackend();
const { port, token, protocol } = handshake;

let socket = null;
let socket2 = null;
let reused = null;
let lastSeen = 0;

try {
  section("handshake");
  check(Number.isInteger(port) && port > 0, "bound an ephemeral loopback port", `port ${port}`);
  check(typeof token === "string" && token.length === 64, "issued a 64-char session token");
  check(protocol === 1, "protocol version", `v${protocol}`);

  section("unauthenticated surface");
  const status = await fetch(`http://127.0.0.1:${port}/api/status`).then((r) => r.json());
  check(status.service === "maximus", "/api/status answers", JSON.stringify(status));
  check(!JSON.stringify(status).includes(token), "/api/status does not leak the token");

  const bad = await fetch(`http://127.0.0.1:${port}/api/session`, {
    method: "POST",
    headers: { Authorization: "Bearer nope" },
  });
  check(bad.status === 401, "a wrong token is refused", `HTTP ${bad.status}`);

  const noAuth = await fetch(`http://127.0.0.1:${port}/api/session`, { method: "POST" });
  check(noAuth.status === 403 || noAuth.status === 401, "a missing token is refused", `HTTP ${noAuth.status}`);

  section("session and websocket");
  const ticket = await openSession(port, token);
  socket = connect(port, ticket);
  await opened(socket);
  socket.addEventListener("message", (frame) => {
    const seq = JSON.parse(frame.data)?.seq;
    if (typeof seq === "number") lastSeen = Math.max(lastSeen, seq);
  });

  const hello = await collect(socket, { until: (e) => e.type === "session.hello", timeoutMs: 10_000 });
  const helloPayload = hello[0].payload;
  check(helloPayload.backend_version !== undefined, "session.hello identifies the backend", helloPayload.backend_version);
  check(Array.isArray(helloPayload.capabilities), "capabilities are declared", helloPayload.capabilities.join(","));
  check(helloPayload.model !== undefined, "the real model id is reported", String(helloPayload.model));
  check(helloPayload.max_context > 0, "the real context size is reported", String(helloPayload.max_context));

  const healthEvents = await collect(socket, { until: (e) => e.type === "health.updated", timeoutMs: 10_000 });
  const health = healthEvents[healthEvents.length - 1].payload;
  check(["connected", "queued", "degraded", "offline"].includes(health.state), "health state", health.state);

  section("a real streamed turn");
  const online = health.state !== "offline";
  if (!online) {
    skip("Strata is unreachable; streaming checks are skipped, not passed.");
  } else {
    socket.send(JSON.stringify({ type: "turn.submit", text: "Reply with exactly these characters: Maximus-ONLINE" }));
    const turn = await collect(socket, {
      until: (e) => ["turn.completed", "turn.cancelled", "turn.failed"].includes(e.type),
    });

    const phases = turn.filter((e) => e.type === "status.phase").map((e) => e.payload.phase);
    const answer = textOf(turn);
    const terminal = turn[turn.length - 1];

    check(turn.some((e) => e.type === "turn.started"), "the user turn was echoed");
    check(phases.length > 0, "progress phases were published", phases.join(" → "));
    check(turn.filter((e) => e.type === "token.delta").length > 1, "the answer arrived in many deltas", `${turn.filter((e) => e.type === "token.delta").length} deltas`);
    check(terminal.type === "turn.completed", "the turn ended in exactly one terminal event", `${terminal.type} ${JSON.stringify(terminal.payload)}`);
    check(answer.includes("Maximus-ONLINE"), "the answer contains the requested text", JSON.stringify(answer.slice(0, 80)));
    check(!JSON.stringify(turn).toLowerCase().includes("reasoning"), "no reasoning text reached the wire");
  }

  section("cancellation");
  if (!online) {
    skip("the cancellation round trip needs a model, and this backend reported itself offline");
  } else {
    // The listener must exist before the submit: turn.started arrives within a few
    // milliseconds, and a listener attached afterwards would simply miss it.
    const started = new Promise((resolve) => {
      const handler = (frame) => {
        const event = JSON.parse(frame.data);
        if (event.type === "turn.started") {
          socket.removeEventListener("message", handler);
          resolve(event);
        }
      };
      socket.addEventListener("message", handler);
      setTimeout(() => resolve(null), 8000);
    });
    socket.send(JSON.stringify({ type: "turn.submit", text: "Write a very detailed 2000-word history of every operating system ever made, one paragraph per year." }));
    const active = await started;
    await delay(1200); // let some tokens stream, so cancellation interrupts real work

    if (active) {
      socket.send(JSON.stringify({ type: "turn.cancel", turn_id: active.turn_id, reason: "user" }));
      const cancelled = await collect(socket, {
        until: (e) => ["turn.cancelled", "turn.completed", "turn.failed"].includes(e.type),
        timeoutMs: 15_000,
      });
      const last = cancelled[cancelled.length - 1];
      check(last.type === "turn.cancelled", "cancellation produced turn.cancelled", `${last.type} ${JSON.stringify(last.payload)}`);

      // What a cancel must buy us: the runtime's single slot is free again. A probe submit
      // is answered with turn.started (accepted) rather than turn.failed/turn_in_progress.
      // turn.started is published before the provider is called, so this measures our own
      // state machine and not who currently holds the GPU.
      // Attach the listener before sending, then await: awaiting collect() first would
      // block the send that the collector is waiting for.
      const probePromise = collect(socket, {
        until: (e) => e.type === "turn.started" || e.type === "turn.failed",
        timeoutMs: 10_000,
      });
      socket.send(JSON.stringify({ type: "turn.submit", text: "Reply with exactly: PROBE-AFTER-CANCEL" }));
      const accepted = (await probePromise).slice(-1)[0];
      check(
        accepted.type === "turn.started",
        "the runtime accepted the next turn after a cancel",
        `${accepted.type}${accepted.payload?.code ? ` ${accepted.payload.code}` : ""}`,
      );
      if (accepted.type === "turn.started") {
        socket.send(JSON.stringify({ type: "turn.cancel", turn_id: accepted.turn_id, reason: "user" }));
        await collect(socket, {
          until: (e) => ["turn.cancelled", "turn.completed", "turn.failed"].includes(e.type),
          timeoutMs: 30_000,
        });
      }
    } else {
      check(false, "no turn.started arrived to cancel");
    }

    // Deliberately not a check. Strata's /status describes the one shared slot — whichever
    // request the server is running right now — and on this machine that includes other
    // clients: the agent driving this test is itself served by the same server, so a busy
    // reading here says nothing about whether *our* stream closed. The claim "cancelling
    // aborts the upstream generation" is verified deterministically, without a shared GPU,
    // by backend/tests/test_cancel_transport.py.
    const strata = await fetch("http://127.0.0.1:8080/status").then((r) => r.json()).catch(() => null);
    console.log(`  --    Strata /status is server-global, so it is reported, not asserted: ${JSON.stringify(strata)}`);
    console.log("  --    upstream abort on cancel: see backend/tests/test_cancel_transport.py");
  }

  section("reconnect replay");
  // Resume from two events before the end: the backend must replay exactly what is
  // newer than the cursor, never a stale duplicate.
  const ticket2 = await openSession(port, token);
  // The cursor this reconnect asks for, snapshotted before the socket opens. `lastSeen` is updated by
  // every frame on every socket, so reading it again in the assertions below measures whatever the
  // replay and the periodic health/perf frames pushed in during the collection window — which is how
  // these two checks came to fail against a healthy build: the cursor moved out from under the
  // expectation, and the replayed frames were the ones blamed.
  const cursor = lastSeen;
  socket2 = connect(port, ticket2, cursor - 2);
  await opened(socket2);
  const arriving = await collectWindow(socket2, 1_200);
  // Both hello and the stored transcript are connection state stamped with the bus cursor,
  // so neither belongs in the replay assertion. Leaving the transcript in here made the
  // first "replayed" frame look like it started one event late.
  const state = arriving.filter(
    (e) => e.type === "session.hello" || e.type === "conversation.transcript",
  );
  const replayOnly = arriving.filter((e) => !state.includes(e));

  check(state.length >= 1 && state[0].type === "session.hello", "hello is the first frame on a reconnect", state.map((e) => e.type).join(","));
  check(state.every((e) => e.seq === state[0].seq), "connection-state frames carry the bus cursor", state.map((e) => `${e.type}@${e.seq}`).join(" "));

  check(replayOnly.length >= 1, "a reconnect replays the buffered tail", `${replayOnly.length} replayed (from seq ${cursor - 2})`);
  check(replayOnly[0]?.seq === cursor - 1, "replay starts exactly after the cursor", `first seq ${replayOnly[0]?.seq}, expected ${cursor - 1} (cursor sent: ${cursor - 2})`);
  check(
    replayOnly.every((e) => e.seq > cursor - 2),
    "nothing at or below the cursor is re-sent",
    replayOnly.map((e) => `${e.type}@${e.seq}`).join(" "),
  );
  socket2.close();

  section("settings over the wire");
  const described = Object.fromEntries(
    (helloPayload.settings ?? []).map((s) => [s.path, s]),
  );
  check(Object.keys(described).length > 0, "hello carries a settings snapshot", `${Object.keys(described).length} settings`);
  check(described["llm.max_tokens"]?.live === true, "a live setting is marked live");
  check(described["server.port"]?.live === false, "a path this process cannot take at all is marked as not live");
  check(
    ["default", "config", "env", "settings"].includes(described["llm.max_tokens"]?.source),
    "the snapshot says where each value came from",
    `llm.max_tokens source: ${described["llm.max_tokens"]?.source}`,
  );

  // A second window on the same backend must see the change too, so the answer is asserted
  // on a socket that never asked for it.
  const watcher = connect(port, await openSession(port, token));
  await opened(watcher);
  await collect(watcher, { until: (e) => e.type === "session.hello", timeoutMs: 10_000 });

  // A probe owes the state it arrives to (ADR-051). This one leaves `llm.max_tokens = 3001` behind
  // when a run aborts before the restore below, and the next run then measures a healthy build with
  // a 3001-token budget: the model spends the whole budget thinking, answers with no text at all,
  // and the streaming checks go red — the failure mode this file's own restore comment describes,
  // measured on 2026-10-18 as 4 streaming checks and 2 replay checks failing for want of an answer.
  // 3001 is this probe's own signature, so arriving to it means the last run did not clean up. The
  // shipped default is read out of the module that defines it rather than copied in here, the way
  // the Rust shell test reads the exit code out of `__main__.py`.
  const PROBE_TOKENS = 3001;
  const arrivedTokens = described["llm.max_tokens"]?.value;
  let baselineTokens = arrivedTokens;
  if (arrivedTokens === PROBE_TOKENS) {
    const configSrc = existsSync(path.join(BACKEND, "maximus", "config.py"))
      ? readFileSync(path.join(BACKEND, "maximus", "config.py"), "utf8")
      : "";
    const shippedDefault = Number(/max_tokens:\s*int = Field\(default=(\d+)/.exec(configSrc)?.[1] ?? Number.NaN);
    if (Number.isFinite(shippedDefault)) {
      socket.send(
        JSON.stringify({ type: "settings.update", patch: { llm: { max_tokens: shippedDefault } } }),
      );
      const cleaned = await collect(socket, {
        until: (e) => e.type.startsWith("settings."),
        timeoutMs: 10_000,
      });
      check(
        cleaned.at(-1)?.payload?.changed?.["llm.max_tokens"] === shippedDefault,
        "a 3001 left by an earlier run is put back to the shipped default before anything is measured",
        `3001 → ${shippedDefault}, the default read out of backend/maximus/config.py`,
      );
      baselineTokens = shippedDefault;
    } else {
      skip("the overlay carries a 3001 from an earlier run and the shipped default is not readable out of config.py — not cleared, and not guessed");
    }
  }

  socket.send(JSON.stringify({ type: "settings.update", patch: { llm: { max_tokens: 3001 } } }));
  const applied = await collect(socket, { until: (e) => e.type.startsWith("settings."), timeoutMs: 10_000 });
  const update = applied.at(-1);
  check(update?.type === "settings.updated", "a valid patch is applied", JSON.stringify(update?.payload));
  check(update?.payload?.changed?.["llm.max_tokens"] === 3001, "and the answer names what changed");
  check(update?.payload?.persisted === true, "and says whether it reached the disk");

  const watched = await collect(watcher, { until: (e) => e.type.startsWith("settings."), timeoutMs: 10_000 });
  check(
    watched.at(-1)?.type === "settings.updated",
    "the change is broadcast to a socket that did not ask for it",
    `watcher saw: ${watched.map((e) => e.type).join(",")}`,
  );

  socket.send(JSON.stringify({ type: "settings.update", patch: { server: { port: 9999 } } }));
  const frozen = await collect(socket, { until: (e) => e.type.startsWith("settings."), timeoutMs: 10_000 });
  // `server.port` is refused, not staged: it is in REFUSED_FIELDS, and since ADR-051 a restart is
  // something a patch can ask for, so a staged bind address would be a way through the loopback
  // guard that begins at a legitimate button. A restart-required path is a different class — checked
  // below, where one is staged rather than refused.
  check(frozen.at(-1)?.type === "settings.rejected", "a refused path is refused, not staged and not stored");
  check(
    (frozen.at(-1)?.payload?.fields ?? []).includes("server.port"),
    "and the refusal names the field",
    JSON.stringify(frozen.at(-1)?.payload),
  );

  socket.send(JSON.stringify({ type: "settings.update", patch: { llm: { temperture: 0.5 } } }));
  const unknown = await collect(socket, { until: (e) => e.type.startsWith("settings."), timeoutMs: 10_000 });
  check(
    unknown.at(-1)?.type === "settings.rejected" &&
      (unknown.at(-1)?.payload?.fields ?? []).includes("llm.temperture"),
    "a setting this build does not know is refused by name",
    JSON.stringify(unknown.at(-1)?.payload),
  );

  const overlayFile = path.join(DATA_DIR, "settings.json");
  check(
    existsSync(overlayFile) &&
      JSON.parse(readFileSync(overlayFile, "utf8"))?.llm?.max_tokens === 3001,
    "the accepted change is in the app's own settings file",
    overlayFile,
  );

  // ADR-051: a restart-required path is no longer refused. It is written to the same file and kept
  // out of this process, and the frame has to say both halves — `staged` for what this patch did and
  // `pending` for everything waiting, because a window that cannot name the whole plan cannot offer
  // to apply it. Nothing here restarts anything: the last check asks for a restart with nothing
  // waiting, which is the guard between a stray click and a restart loop.
  const originalBytes = described["logging.max_bytes"]?.value;
  if (typeof originalBytes === "number") {
    const stagedBytes = originalBytes === 4194304 ? 2097152 : 4194304;
    socket.send(
      JSON.stringify({ type: "settings.update", patch: { logging: { max_bytes: stagedBytes } } }),
    );
    const stagedRun = await collect(socket, {
      until: (e) => e.type.startsWith("settings."),
      timeoutMs: 10_000,
    });
    const stagedFrame = stagedRun.at(-1);
    check(
      stagedFrame?.type === "settings.updated",
      "a restart-required patch is accepted rather than refused",
      JSON.stringify(stagedFrame?.payload),
    );
    check(
      stagedFrame?.payload?.staged?.["logging.max_bytes"] === stagedBytes &&
        stagedFrame?.payload?.changed?.["logging.max_bytes"] === undefined,
      "the answer says it was staged, and that this process did not take it",
      `staged ${stagedFrame?.payload?.staged?.["logging.max_bytes"]}, changed ${JSON.stringify(stagedFrame?.payload?.changed)}`,
    );
    check(
      stagedFrame?.payload?.pending?.["logging.max_bytes"] === stagedBytes,
      "and carries the whole waiting set, not only this patch",
      JSON.stringify(stagedFrame?.payload?.pending),
    );
    check(
      JSON.parse(readFileSync(overlayFile, "utf8"))?.logging?.max_bytes === stagedBytes,
      "the plan is in the file the next launch reads",
      overlayFile,
    );

    // Putting the row back to what this process runs with is a withdrawal, not a second plan: the
    // waiting set empties and the file stops carrying the value. This is the half that keeps the
    // offer honest — a plan nobody can undo is a plan that outlives the decision.
    socket.send(
      JSON.stringify({ type: "settings.update", patch: { logging: { max_bytes: originalBytes } } }),
    );
    const undone = await collect(socket, {
      until: (e) => e.type.startsWith("settings."),
      timeoutMs: 10_000,
    });
    check(
      undone.at(-1)?.payload?.pending?.["logging.max_bytes"] === undefined,
      "patching it back to the running value withdraws the plan",
      `pending: ${JSON.stringify(undone.at(-1)?.payload?.pending)}`,
    );
    check(
      JSON.parse(readFileSync(overlayFile, "utf8"))?.logging?.max_bytes !== stagedBytes,
      "and the file stops carrying it",
      `logging.max_bytes in the file: ${JSON.parse(readFileSync(overlayFile, "utf8"))?.logging?.max_bytes}`,
    );

    socket.send(JSON.stringify({ type: "settings.restart" }));
    const refusedRestart = await collect(socket, {
      until: (e) => e.type.startsWith("settings."),
      timeoutMs: 10_000,
    });
    check(
      refusedRestart.at(-1)?.type === "settings.rejected" &&
        (refusedRestart.at(-1)?.payload?.reason ?? "").includes("nothing is waiting"),
      "a restart with nothing staged is refused, so a stray click cannot start a restart loop",
      JSON.stringify(refusedRestart.at(-1)?.payload),
    );
  } else {
    skip(`the snapshot carried no logging.max_bytes to stage — value: ${described["logging.max_bytes"]?.value}`);
  }

  // Put it back. A probe that leaves a setting behind changes what the next run measures, and
  // this one did: the run after a smoke test started with `llm.max_tokens = 3001` applied from
  // the overlay, and the model spent the whole budget thinking before it answered, so the
  // streaming checks failed against a healthy build. The restore is asserted rather than
  // assumed, because "the probe cleaned up" is exactly the claim that needs a check.
  const original = baselineTokens;
  if (typeof original === "number" && original !== PROBE_TOKENS) {
    socket.send(
      JSON.stringify({ type: "settings.update", patch: { llm: { max_tokens: original } } }),
    );
    const restored = await collect(socket, {
      until: (e) => e.type.startsWith("settings."),
      timeoutMs: 10_000,
    });
    check(
      restored.at(-1)?.payload?.changed?.["llm.max_tokens"] === original,
      "and the probe puts the setting back as it found it",
      `restored to ${original}`,
    );
  } else {
    check(
      typeof original === "number",
      "the snapshot carried the value the probe has to restore",
      `llm.max_tokens value: ${original}`,
    );
  }
  watcher.close();

  section("refusals");
  // Control first: a fresh ticket must still work, or the two checks below prove nothing.
  const controlTicket = await openSession(port, token);
  const control = connect(port, controlTicket);
  const controlOutcome = await outcomeOf(control);
  check(controlOutcome.kind === "open", "a fresh ticket still opens a session", controlOutcome.kind);
  control.close();

  // Over a real socket, uvicorn refuses a pre-accept close as a failed handshake;
  // either way the socket must never become usable.
  reused = connect(port, "not-a-real-ticket");
  const bogus = await outcomeOf(reused);
  check(bogus.kind !== "open", "an unknown ticket never yields a usable socket", JSON.stringify(bogus));

  const replayedTicket = connect(port, ticket); // already consumed above
  const replayOutcome = await outcomeOf(replayedTicket);
  check(replayOutcome.kind !== "open", "a consumed ticket cannot be replayed", JSON.stringify(replayOutcome));
} catch (error) {
  check(false, "the smoke run completed", error instanceof Error ? error.message : String(error));
} finally {
  section("shutdown");
  for (const ws of [socket, socket2, reused]) {
    try {
      ws?.close();
    } catch {
      /* already gone */
    }
  }
  // Close the pipes before killing: leaving them open races with libuv on exit.
  for (const stream of [child.stdout, child.stderr, child.stdin]) {
    try {
      stream?.destroy();
    } catch {
      /* already gone */
    }
  }
  // Snapshot the tree before killing it. The venv's python.exe is a redirector that
  // re-launches the base interpreter, so the process holding the port and the token is a
  // *child* of the pid we spawned — killing the pid we hold is not obviously enough, and
  // the tree is what has to be checked.
  const rowsBefore = processRows();
  const tree = rowsBefore ? descendantsOf(child.pid, rowsBefore) : null;

  child.kill();
  await delay(500);

  if (tree === null) {
    skip("no project venv found; the orphan-after-kill check was not exercised");
  } else {
    const alive = new Set((processRows() ?? []).map((row) => row.ProcessId));
    const orphans = tree.filter((pid) => alive.has(pid));
    check(
      orphans.length === 0,
      "killing the backend left nothing holding a port and a token",
      orphans.length
        ? `surviving pids: ${orphans.join(", ")}`
        : `all ${tree.length} descendant(s) of pid ${child.pid} exited`,
    );

    // The consequence that matters: the port is free again, so a restart cannot collide
    // with a process nobody can see.
    const stillBound = spawnSync(
      "powershell.exe",
      [
        "-NoProfile",
        "-Command",
        `(Get-NetTCPConnection -LocalPort ${port} -State Listen -ErrorAction SilentlyContinue | Measure-Object).Count`,
      ],
      { encoding: "utf8" },
    );
    check(
      stillBound.status === 0 && Number(stillBound.stdout.trim()) === 0,
      "the port is released after the kill",
      `port ${port}: ${stillBound.stdout.trim() || "?"} listener(s)`,
    );
  }

  if (stderr.length) console.log(`\nbackend stderr:\n${stderr.join("").slice(0, 2000)}`);
}

// The `N/N passed` line used to be the whole report, so a run that measured nothing about streaming,
// cancellation or the process tree still read as a clean sweep. A `--` line is a claim this build did
// not answer, and the summary has to say how many of them there were.
console.log(
  `\n${checks - failures}/${checks} checks passed` +
    (skipped ? `, ${skipped} claim(s) not measured` : ""),
);
process.exit(failures === 0 ? 0 : 1);
