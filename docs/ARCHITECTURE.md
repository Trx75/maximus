# Architecture

## 1. Design constraints measured on this machine

These are not assumptions. They were probed on 2026-10-12 and they shape the design.

| Measurement | Value | Consequence |
|---|---|---|
| Strata engine version | `0.1.43` | pin behaviour to this; re-verify on upgrade |
| Model ID | `qwen3.8-flash-next-iq3_s` | discovered at runtime, never hardcoded as a default |
| Context window | 262 144 tokens | history budget is derived from `/health.max_context` |
| API key | `api_key: false` | no secret to store; still send a placeholder header |
| Serve slots | **one** (`/status.busy`, `/status.queued`) | Maximus requests queue behind other clients; "queued" is a UI state, not an error |
| Decode speed | 80–115 tok/s | streaming is worth it; sentence-chunked TTS is feasible |
| VRAM free while loaded | **32 MiB** (24 784 / 25 757 MiB used) | ASR, VAD, wake word and TTS must be **CPU-only** |
| CPU / RAM | Threadripper 3970X, 32c/64t, 256 GB | CPU speech is comfortably viable |
| Streaming shape | `delta.reasoning_content` separate from `delta.content`; `: keep-alive` comment lines | provider must parse both and drop comments |
| Tool calling | works, `finish_reason: "tool_calls"` | tool loop is real, not aspirational |
| Cancellation | closing the socket stops generation (`busy:false`, output frozen) | cancel = abort task + close stream; peer sees the close ~1 ms after cancel, Strata frees the slot ~266 ms after |
| Reasoning exposure | `reasoning_content` present in responses | filtered at the provider boundary; shown only on a live channel a window opens (ADR-004, amended by ADR-087) |
| WebView2 runtime | `154.0.4258.62` installed system-wide | Tauri can use the system WebView; no Chromium to bundle or patch |
| venv `Scripts\python.exe` | a redirector that spawns the base interpreter, which holds the port | shutdown must target the process tree; wrapper launchers can orphan the listener |

## 2. Module map

```
backend/maximus/
  config.py          layered config: defaults < config.toml < env < runtime flags
  settings.py        the live half of that config: what a running process may adopt, what
                     needs a restart, and the settings.json overlay the app owns (ADR-019)
  clock.py           (added 2026-11-01, ADR-136) what this process means by "now", and the only thing
                     allowed to answer: `AppClock.now()` is a naive wall clock in the configured zone,
                     `to_utc()` turns a naive wall time into the ISO instant the wire uses. Empty means
                     the machine's own zone and takes the literal `datetime.now()` path rather than
                     reconstructing it; `daylight_saving` is one hour undone *before* the zone is
                     attached, a shift and not a rule about when a zone switches. A name this build
                     cannot resolve raises `UnknownZone` at the patch — it is never fallen back through,
                     and `tzdata` is a declared dependency because Windows ships no IANA database.
                     Since ADR-189 it also answers `time_note()`: one sentence naming today and the
                     hour for the model's request, written from the same naive wall `now()` gives and
                     an offset measured against `instant()`, so the line agrees with the clock the
                     jobs fire on even under the `daylight_saving` shift
  settings_help.py   one sentence per setting (ADR-059). The only copy of that prose: it goes out
                     on the wire with the row, is painted as the info bubble on the control, and is
                     printed in the generated settings reference. A setting with no sentence is
                     reported by a test, not left blank
  helppages.py       where this build's help site lives (beside the frozen executable, or the
                     repository's `help/` in a development tree) and how it reaches a browser:
                     `osopen.hand_to_os` on a path this module resolved itself, never a path or
                     a URL the page supplied. `index_page()` answering `None` is what keeps the
                     help chip off a build that ships no help (ADR-059)
  osopen.py          one door from a path to the operating system's own file association
                     (ADR-170): ShellExecute via `os.startfile` over the resolved path — never
                     a shell string, and the association is the machine's, never a program
                     table of ours. Shared by the help/report door and the corpus map's
                     `documents.open_file`; the returned word says the request was **handed
                     over and accepted**, never that a window appeared
  ospick.py          one door from the sidecar to the person's own native dialogs — the folder
                     pick (ADR-172) and, since ADR-191, the save-as behind an enlarged picture's
                     `save…` button: Tk's `filedialog.askdirectory`, `mustexist=True`, topmost —
                     a background process's dialog that opened *behind* the app window would
                     read as a dead button — and the Tk root is withdrawn the moment it
                     exists. Stdlib, zero new dependencies, and the `ImportError` door sits
                     at the module import **written unconditionally inside the `try`** so the
                     import graph sees it — but ADR-195 measured the limit of that argument:
                     the spec's `excludes` line outvotes the graph, and it named tkinter from
                     before this door existed, so installed bundles answered browse with the
                     refusal sentence from 172 to 195 while every gate stayed green. What
                     carries the claim now is `picker --self-test` (`ospick.picker_self_test`):
                     the packaging step and the portable probe run it against the frozen
                     sidecar — a real root created, withdrawn, both dialog callables read,
                     destroyed, nothing shown. Returns one string — `""` is the person closing the
                     dialog, an answer not a failure — and reads no byte of the directory it
                     names; the write of an intent stays the `documents.add_source` press it
                     always was. A build packaged without Tk raises `PickerUnavailable`,
                     which the service answers with a sentence, never a trace. The ADR-191
                     half (`save_picture`) pre-fills a **name** only — every separator and
                     forbidden character folded away by `_safe_filename` — and returns the
                     path the person's own hand chose, `""` for a closed dialog; it opens
                     nothing and writes nothing itself, the write being its caller's, after
                     the answer
  about.py           what this build can honestly say about itself (ADR-071): the version each of
                     four manifests declares, the date — by one of three routes, and the panel says
                     which — the credits, and the licence summary read out of the machine block of
                     the report this build carries. Git is asked only of a source checkout, and a
                     file's modification time is never a date: that is the moment a folder was copied
  __main__.py        process entry: resolve port, mint token, start FastAPI, graceful shutdown;
                     `maximus voice` reports the audio surface this machine offers and exits
  process_guard.py   the sidecar noticing that the process which started it has gone away
                     (ADR-020) — the only defence against an orphan when the shell is killed
  events.py          typed event/command envelopes (pydantic) — the single source of truth
  llm/
    types.py         Message, MessageImage (ADR-152: a picture on the turn's user message —
                     media type plus base64, spelled per dialect by each adapter), ToolCall,
                     Usage, Timings, FinishReason
    provider.py      LLMProvider protocol: health(), models(), stream(), complete(), cancel()
    strata.py        Strata implementation (OpenAI-compat /v1 + /health + /status + /metrics)
  agent/
    runtime.py       TurnRuntime: one turn at a time, cancellable, emits events;
                     history assembly is still `_context()` here — splitting it into
                     context.py is deferred until token budgeting needs it   (M2, partial)
                     Since ADR-189 each assembled request also carries one clock line — a
                     `time_note_hook` (the shared AppClock's bound method) asked per ask, its
                     answer a system message below the skills and above the recall block,
                     never in `_history` or a record, so the model knows the date without
                     paying a tool call for it. Since ADR-191 a request from a build that
                     reads answer pictures also carries one capability line — the markdown
                     form, the six types and the three ceilings quoted off
                     `answer_pictures`' own constants so claim and gate cannot drift — gated
                     on that hook being wired (a runtime without one promises nothing) and
                     absent from `_job_context`, because job turns carry no pictures and the
                     claim would be false of them
    tools.py         (M4, shipped) ToolRunner: validate → decide → ask → (wait) → call → truncate,
                     the frames every call publishes, and the tool message keyed to the
                     call it answers. The only place a tool call becomes an effect. The
                     parenthesised step is ADR-067: a desktop call that was allowed may wait for
                     the machine to go quiet, and that wait is a frame rather than a failure
    builtins.py      (M5, shipped) the tools Maximus implements itself rather than borrowing
                     from a server: `memory_remember`, and since ADR-163 `documents_search` and
                     `documents_status` behind the restart-required `[rag].enabled`, all
                     registered under the `maximus` server name so they pass the same five
                     checks as anything that arrives over MCP. `register_local` skips
                     `classify()` — the effect is **compiled from this source file**, and both
                     documents tools are `read-only`, so the policy tier answers `allow`: the
                     call is visible, classified and logged and asks nobody, until a person's
                     `[permissions]` entry names the tool and forces a card or a refusal
                     (policy may raise, never widen)
  store/
    db.py            SQLite open: WAL + pragmas, crash-safe per-step migration runner
    migrations.py    ordered schema steps; v1 is the raw conversation log, v2 the memory layer,
                     v7 the attachment rows (the bytes are a file on disk, never a column),
                     v10 the tool-call log (what a turn did, one row per call — ADR-111),
                     v11 the proposal's stage (which pass wrote a journal row — ADR-126),
                     v12 the files a browser call saved (paths, not bytes — ADR-138),
                     v13 the document index — which roots a person added, and what a run found
                     under them (ADR-161),
                     v14 the night clock's run ledger — one row per scheduled fire, what it
                     walked and what it refused (ADR-165)
    conversations.py ConversationStore: append, read back, the payload a fresh page paints
    attachments.py   (added 2026-10-20) AttachmentStore: the copy of a file the person attached, the
                     name this process chose for it, the row that makes that file findable, and the
                     three caps — 4 MiB a file, 4 a message, 32 a conversation — each a refusal that
                     names its own number. Two bounded readings of the bytes exist and both sniff
                     before they read: the answer-pictures side (out), and `model_image_for` (in,
                     ADR-152) — an attached copy whose first 32 bytes say PNG/JPEG/GIF/WebP and
                     that fits 2 MiB rides the turn's user message as a picture. Reading the
                     *contents* of anything else — text, code, an archive — is still a tool
    memory.py        (M5, shipped) MemoryStore: facts with provenance, revisions, conflicts,
                     FTS5 search, the recall block, the explorer's surface, export — and, since
                     ADR-113, one fallback query for a turn whose words were mistyped
    jobs.py          (added 2026-10-17) JobStore: the two tables — `jobs` is what the person
                     asked for and may edit at any moment, `job_runs` is what actually happened
                     — plus the stamp the owed rule compares against, the panel's surface, and
                     counts taken from the tables rather than from the rows handed to the page
    documents.py     (added 2026-11-08, ADR-161; v14 table joined 2026-11-09, ADR-165)
                     DocumentsStore: the two v13 tables — `doc_sources` is the standing intent
                     ("index this directory"), `doc_files` is one row per file a walk named under
                     it — plus v14's `doc_runs`, one row per night-clock fire, and the questions
                     the indexer and the panel ADR-162 now asks: `add_source` / `remove_source` / `list_sources` for the
                     intents,
                     `unchanged` for the incremental rule (a digest is trusted only against a row
                     whose status says the last run *succeeded*), `record_file` for this file's
                     outcome — `indexed`, `failed` or `skipped`, carrying the sentence `extract.py`
                     raised so the panel can show the words it logged — `forget_file` for a file the
                     walk named and then could not read, `vanished_files` for the rows a walk no
                     longer sees (the retirement list), `files_for_root` with a `limit` and a
                     `truncated` flag for ADR-162's page, `search_files(query)` for ADR-167's
                     folder-agnostic search (one SQL `LIKE` across **every** root with an explicit
                     `ESCAPE '\'` and the needle's own `%`/`_`/`\` escaped first — a person typing
                     `report_2024` means the underscore — and the same `limit + 1`/`truncated`
                     idiom, so both pages answer "is this the whole story" the same way; it lives
                     here rather than as a client-side filter because filtering one 500-row page
                     and calling the result the corpus is the lie a search must not tell), and
                     `counts` for totals taken from the tables. Deleting a source cascades: "stop
                     indexing this folder" answers "which of my files are in the collection" in one
                     statement, and a re-add starts from an honest empty, because the vectors behind
                     a removed root may already be gone from Qdrant and a stale `indexed` row would
                     then lie about files this database has never heard of. ADR-165 grew this store
                     a third table's questions — `record_run` writes the v14 `doc_runs` row one
                     night fire earns (all of it, including a fire that refused everything), and
                     `last_run` answers "when did the clock last fire", which is the one read
                     catch-up cannot do without
  server/
    app.py           FastAPI app, WebSocket endpoint, token auth, loopback bind
    bus.py           event bus: ordered, replayable, per-client subscription
    cors.py          exact-origin allowlist for the browser-facing endpoints (ADR-014)
  voice/             (M3, shipped) availability.py (what this machine actually has),
                     capture.py (ffmpeg dshow), vad.py (energy + hysteresis), audio.py
                     (format math), asr.py / tts.py / tts_http.py (host clients),
                     tts_piper.py (ADR-101: piper-tts as a library, CPU-only, one voice per
                     language pinned by sha256, one sentence per chunk, no fallback),
                     hostproc.py (spawn, deadline, JSON-line contract),
                     pipeline.py (the state machine);
                     hosts/asr-host.ps1 and hosts/tts-host.ps1 are the SAPI boundary,
                     hosts/tts-play-queue-host.ps1 is the one long-lived player a Piper
                     sentence is handed to,
                     hosts/default-input-host.ps1 asks the endpoint mapper which microphone
                     Windows itself prefers (COM interop, no new dependency)
  mcp/               (M4, shipped) discovery.py (the user's own MCP config, read-only, the pin rule
                     that refuses a floating version, and — since ADR-133 — the two transports this
                     build speaks plus the url and header rules every row is checked against, whether
                     it came from the panel or from a hand edit), own.py (ADR-036/068: this build's
                     own definitions file, the defaults it seeds into a file that does not exist yet
                     (ADR-064/069 wrote it with the desktop server on and the search server off,
                     ADR-095 moved both shipped rows to off, and since ADR-198 the seed writes one
                     row more — the bundled mail server, and it writes that one **on**), and the two
                     vetoes
                     it may hold — `disabled`, names it
                     must not start, and `disabled_tools`, tools it must not offer; a row carries its
                     transport, its address and its header *names*, and `repin()` refuses an endpoint
                     because there is no release of a url to move it to), lifecycle.py
                     (ADR-065: one task per transport, so a cancel scope is entered and exited by
                     the task that opened it), client.py (McpHub: sessions,
                     statuses, what each server advertised, the environment every child is assembled
                     from — the SDK's thirteen inherited names plus that row's own, never
                     `os.environ` — and the kill-on-close job object a `kernel_guard` row is put
                     inside, with a `GuardUnavailable` refusal when it cannot be; for a remote row it
                     dials the address over streamable-http instead of starting a process, and the
                     url is checked a second time here so a hand-edited file cannot reach the wire
                     with a cleartext remote address), registry.py (the effect table — bare
                     names, and `server:tool` keys for a server whose verdicts were read off disk
                     rather than measured on the wire — the
                     qualified names that keep two servers from colliding, and the per-tool rows
                     the panel draws), validation.py
                     (the schema the server published is the authority), stack.py (wires the
                     four together and owns their lifecycle), desktop.py (ADR-067: the ownership
                     lease the windows-mcp server holds over the mouse and keyboard, waited out
                     rather than failed — it waits and reports, it never decides), releases.py
                     (ADR-088: what the *package index* — pypi.org, registry.npmjs.org, both named as
                     constants — says the newest plain release of a pinned row is; the public MCP
                     registry answers a different question and its version is a publisher's claim about
                     a server), update.py (ADR-088: the whole of what one *update* click may do — two
                     writes, one argument in this build's own definitions file and one
                     `npm install --ignore-scripts` into the tree the built-in browser row came from,
                     six refusals before either, and the version read back out of the manifest rather
                     than taken from an exit code), bundles.py (ADR-154: the whole of what one
                     *install bundle* click may do — a `.mcpb` ZIP whose `manifest.json` is read with
                     pydantic and refused (zip-slip member, caps, unknown server type, a manifest
                     command that is an absolute path, a required `user_config` key nobody answered)
                     **before anything is written**; one pinned `<name>@<version>` tree unpacked under
                     `<data>/mcp_bundles/`, rolled back if the store then refuses the row, and an
                     ordinary stdio row handed to `own.py`, so the name rule, the pin rule and the
                     classification wall are unchanged by construction; the manifest's runtime words
                     `node`/`python`/`uv` resolved to the runtimes this build carries or can find —
                     `tools/uv/uv.exe` is staged into every bundle since this milestone, and a uv-type
                     row starts as `uv run --directory <unpacked tree> <entry>`; a signature between
                     the `MCPB_SIG_V1` markers reported as *signed (not verified)*, never *verified*,
                     because the format defines no trust root; and a `mcp.remove` of an installed row
                     retiring its tree — once no kept row still references it)
  permissions/       (M4, shipped) policy.py (effect → allow/confirm/deny, exact-name and glob
                     overrides, stricter-wins), approvals.py (the ledger: open, answer, expire,
                     cancel, and deny-everything-on-shutdown), sounds.py (ADR-153's card cue and
                     the player a card fires when it opens — never raises; since ADR-175 the cue
                     is the shipped ``maximus/assets/approval-quack.wav``, the person's own
                     recording, not a synthesis)
  shell/             (ADR-034, shipped) service.py: finds the shell this machine has (`pwsh`, then
                     `powershell`, then the one in %SystemRoot%), and runs one command at a time in
                     one of two ways — hidden, with both streams merged into one pipe, or in a
                     console window the person can watch, captured through the script's own
                     `Tee-Object` because a pipe and a visible console cannot both own the same
                     stream. It normalises what comes back (UTF-8 preamble, the program's exit code,
                     no ANSI, a size bound stated inside the text) and stops a whole process tree
                     on a timeout
  delegation/        (ADR-028, built 2026-10-30 by ADR-102) service.py: resolves `[delegation]`
                     against the tool-server definitions in the order ADR-028 sets out — the section
                     on, the named row present and switched on, its directory absolute, present and
                     taking a write (asked with a temp file, never assumed), and the worker not
                     pointed at the endpoint this process is asking — and answers every failure with
                     a problem line rather than an exception, because a process with a broken
                     delegation row still has to answer turns and say what it refused. It holds the
                     three bounds a running process reads per call (`timeout_s`, `max_output_chars`,
                     `max_per_turn`), the per-turn count, the sentence the approval card adds, and
                     the `available`/`armed` split the panel draws. It never spawns anything: the
                     plan it hands `__main__._repoint_worker` is an ordinary `ServerSpec` with `cwd`
                     and `kernel_guard=True`, and from there the worker runs through the same
                     discovery, classification, policy, ledger and panel as every other row
  dream/             (M6, shipped) pipeline.py (the nine stages, the framing rule, the strict
                     array parse, and the report — no tool import exists in this package),
                     scheduler.py (the clock, the idle gate, the one catch-up run a launch
                     may owe — and a log line naming which of its five outcomes happened,
                     including the 900 s grace that used to return in silence, one job at a
                     time, the journal paint's config fields); store/
                     dream.py owns the three tables, the stage-boundary checkpoint and the
                     journal surface
  jobs/              (added 2026-10-17) recurrence.py (six words and a count — minute/hour/day/week
                     as one fixed stride measured from the anchor, month/year as calendar steps of
                     1 and 12 months times that count, all on the app clock's naive wall clock —
                     `clock.py`'s, which is this machine's own while `[clock].timezone` is empty — with the
                     month-end clamp measured from the anchor so a job on the 31st comes back in
                     March instead of drifting to the 28th, and describe_interval() saying one
                     schedule in words the panel mirrors); scheduler.py (the clock, the
                     idle gate, one catch-up per job per launch, the run row opened before the
                     answer exists, one run at a time, the run-log line); store/jobs.py owns the
                     two tables
  skills/            (added 2026-10-17) store.py (one JSON file per skill under `[skills].dir`, the
                     id being the file name and the file name the id, an unreadable file named with
                     its reason instead of skipped, `SKILL_LIMIT` 200 as a page and a `truncated`
                     flag, and the injected block built under `max_context_chars` with the header
                     charged to the same budget — so `injected`/`omitted` come from the walk that
                     built it and cannot disagree with it); service.py (the surface, the refusals,
                     and the one-slot rule: a distillation is refused rather than queued behind a
                     typed turn); distiller.py (one model call over the transcript this process is
                     holding, wrapped in `<conversation>` markers behind an explicit
                     data-not-instruction rule, `tools: []` by construction, an answer that is not
                     the JSON object refused in words, and a `note` saying how many messages it
                     read). No table, no scheduler, no tool import in this package
  rag/               (added 2026-11-08, ADR-160/161/162/163 — **the series has closed**: the
                     connection, the read, the panel and the model's two questions are all built;
                     what enters a collection is still a human's decision — the model can now
                     **ask** the collection, never change it — and since ADR-165 the human can
                     also decide **when**: the night clock re-walks the declared folders
                     unattended, and it reads them exactly as a press does, never touching a
                     file)
                     qdrant.py (a REST client over the already-pinned httpx — two GETs, two PUTs, two
                     POSTs and one DELETE, no `qdrant-client`, and a client built per use because host
                     and port are **live**
                     settings; two gates, `check_rag` answering the address's shape without ever
                     dialling a socket and `availability()` answering reachability without ever
                     raising; the credential an `x-api-key` header never a URL that reaches a log; and
                     every write asking for `wait` as a **query parameter**, because this build
                     measured that Qdrant 1.20.0 accepts a body-level `wait` and ignores it);
                     extract.py (text out of the person's own files with no extraction zoo: OOXML and
                     ODF as ZIP+XML through stdlib `zipfile` + ElementTree, HTML through the stdlib
                     parser, text with an encoding fallback, PDF through pypdf — legacy binary Office
                     refused **by name**, scanned pages refused as a *no-text* sentence rather than
                     indexed as zero chunks, and `extract_text_guarded` running one parse in a
                     `spawn` child behind a measured **120 s** wall and reaping the child on every
                     return path. The corpus this module reads is read-only by law and by test);
                     chunking.py (a boundary ladder, `CHUNK_CAP_CHARS = 1800` chosen by a benchmark
                     over 143 of this machine's own documents rather than guessed, 200-char overlap
                     labelled as unvaried by that run); embedder.py (fastembed behind the `[rag]`
                     extra exactly as whisper and piper sit behind theirs — `package_present()`
                     answers before any socket is spent, so a build without the extra probes and
                     reports instead of dying — nomic-embed-text-v1.5-Q at the pinned **768**, its
                     task prefixes applied at the boundary, and its French weakness named rather than
                     assumed away; and since ADR-164 **two places the weights may come from**,
                     `<data>/models/rag` first and `models/rag` beside the frozen executable second,
                     found by `weights_present()` looking for an ONNX graph rather than for the pinned
                     registry name — the `-Q` entry caches under the *unquantized* repository
                     directory — with the read-only bundle directory proven to survive a load
                     untouched, so 131 MB is never duplicated into the data dir. And one transport
                     correction landed at ADR-162's live tier: the points-delete body is
                     `{"filter": …}` **singular** — the plural this method shipped was answered by
                     Qdrant 1.20.0 with a 400 no fake minded, and because `_index_one` deletes a
                     file's old points before upserting the new ones, that 400 failed the first
                     write of every new file, not just retirements); since ADR-170 also
                     `scroll_points`, the enumerate door the map needed: `POST points/scroll`
                     with `with_vector: true`, paged on the endpoint's own cursor — whose key is
                     **`next_page_offset`**, a name this row first misread as `next_page` in the
                     client, its fake fixture and its witness at once, so a live 70-point
                     collection mapped as 64 until an independent REST read said so
                     (2026-11-11, the row's own live tier; the scar is in `scroll_points`'s own
                     docstring) — and measured, not guessed, on this machine's Qdrant 1.20.0,
                     where `POST points/scan` answers **404** (an earlier draft of the row
                     planned on scan; the live probe got an empty body where JSON should have
                     been, and the status re-test said why); index.py (the walk under the roots in `store/documents.py`, the
                     per-file sha256 that decides what is never re-read, `point_id(path, sha256,
                     ordinal)` — path included, because this corpus turned out to hold five
                     byte-identical copies and a content-only id silently merged them — the
                     delete-before-upsert and the retirement of a vanished file's points by payload
                     path, and every failure sentence naming its own file — plus, since ADR-167,
                     `index_file(path, …)`: the one-file press's run, same fatal doors, same
                     incremental rule, the very `_index_one` the walk calls per file, the **store
                     row** as scope (no row, no walk — a refusal, not a hash of a typed path) and
                     two deliberate absences, no retirement (that is a statement about a whole
                     root's walk) and no `add_source`; and the walk's link guard, **measured and
                     corrected** the day recursion was asked for (2026-11-10): `os.walk`'s
                     `followlinks=False` stops symlinks but walks straight through Windows
                     **junctions** (`os.path.islink` is False for reparse points) — a probe on this
                     machine indexed a planted file outside the root through a junction inside it —
                     so `_walk_files` now prunes linked `dirnames` explicitly, and the guard
                     sentence is true of both halves because a test walks a junction and demands
                     the planted file never gets a row); service.py (ADR-162,
                     the one owner of walks between the five `documents.*` commands and this
                     package: `documents_capability(store_present, extra_present)` decides what
                     `session.hello` announces — the store's v13 tables **and** the `[rag]` extra,
                     and deliberately *not* `rag.enabled`, because a switched-off layer is a panel
                     row to fix while a missing layer gets no chip at all; one walk at a time,
                     spawned not awaited, a second ask refused with a sentence naming the root that
                     holds the slot, because two walks over one root would race the
                     delete-before-upsert the incremental rule is built on; stop cooperative at
                     file boundaries, a `threading.Event` `index_root` checks between files, so a
                     parse already inside `extract_text_guarded` runs out its measured 120 s wall
                     and the surface's `stopping` flag lets the panel say so instead of looking
                     deaf; every refusal — switch off, extra missing, path not a folder, database
                     unreachable — one printed sentence on the surface and a closing frame, never
                     an exception on the wire, except the one `availability()` False that is *not*
                     a refusal: `collection_missing`, because the walk is what creates the
                     collection; the database dial asked once per process, off-loop, before the
                     `started` frame so one press never announces a walk that was never possible;
                     and the per-file frames bridged onto the event loop with
                     `loop.call_soon_threadsafe`, because the bus's subscriber queues are asyncio
                     objects and a worker thread putting into one is a race, not a publish. Since
                     ADR-163 the same service is also the model's door: `model_search` /
                     `model_status` run the sentences below off the event loop with
                     `asyncio.to_thread`, and the query embedder is **one object per process** —
                     the first embed measured 1 897 ms, every one after it 19-25 ms, and a fresh
                     session per call would make the model pay the weights bill per question; it
                     cannot drift from settings, because `rag.embed_model` is restart-required).
                     ADR-165 gave this service two seams for the night clock: `set_state_augment`,
                     the one place the clock's six fields get stamped onto every
                     `DocumentsSurface` this process paints — hello included, set once at the
                     composition root, so the service stays the **one** author of that frame —
                     and `index` returning its `DocumentsRunSummary` to whoever awaited it, which
                     is what lets a fire's ledger row carry the walk's real numbers instead of a
                     guess made somewhere else. Both seams ride on `serve()`'s construction order —
                     the service is built **before** the settings service it reads through — and
                     that order now carries a pinned law: the root declares the `settings` cell at
                     `None` before this service exists, because `SettingsService.__init__` runs
                     `_apply_live`, the clock's `apply_config` repaints, and that paint crosses the
                     service's `rag_source` closure while the name still holds no value — the first
                     launch with that order died with `NameError: cannot access free variable
                     'settings'` before printing a port, caught by the supervision tier
                     (2026-11-09); unbound reads answer from the launch `config`, which at that
                     instant already is the overlay-folded truth, and bound reads from the live
                     service, which is what a patch replaces). ADR-166 gave the person's own press
                     the same loop: `walk_all()` walks `list_sources()` in order awaiting that same
                     `index` per root — the fire's shape, not a second path to the collection — with
                     two named deviations: a press writes **no** `doc_runs` row (the ledger's only
                     writer stays the clock), and a **stopped** root ends the sequence (a Stop press
                     says stop to this walk and a press has no await-sever to fall back on) while
                     refused and fatally-failed roots do not; the empty corpus answers the clock's
                     own sentence verbatim). ADR-167 added the person's **per-file verbs**:
                     `update_file(path, query)` claims the one slot under the **row's** root,
                     awaits like `index` (one file can still cost the extractor's wall), frames
                     started/finished naming the `path`, puts the failure sentence in the closing
                     frame's `detail` (for one file that sentence *is* the news), writes no
                     `doc_runs` row, and rides the fresh `documents.files` page back — the
                     `query` the press was made from picks **which** page repaints, so pressing
                     update from a search repaints the search; `remove_file(path, query)` deletes
                     **points first, then the row** (the named reversal of `remove_source`: both
                     halves are this call's to attempt, so a refused delete leaves row and
                     vectors both standing, with a sentence saying so), clears the point count on
                     success, and claims no slot and asks no switch (the delete is idempotent by
                     payload, and cleanup of derived data is what a person whose retrieval is off
                     may still need); `files_payload(root, query)` answers the folder-agnostic
                     search from `store.search_files` — corpus-wide rows, corpus-wide counts,
                     `root:""` plus the echoed needle; and every shared refusal is spelled
                     **once** in `_already_walking()` / `_switch_refusal()`, so the walk's words
                     and a file press's words cannot drift). ADR-170 added the **corpus map**
                     and the **OS hand-off**: `get_map(max_nodes)` answers one ask with the
                     whole map as one frame — a read of derived data asking no switch, claiming
                     no slot but still meeting a running walk's single-flight sentence, because
                     a map drawn from a collection mid-write is the one lie this panel will not
                     tell; the availability door with `collection_missing` answering the empty
                     map at `points: 0`; and `_map_work` off-loop, importing `rag.map`
                     **lazily** — the `embedder.py` fastembed door restated for numpy, since a
                     module-scope import would make the whole service unimportable without the
                     extra; `open_file(path)` keys on the store row (the check that makes a
                     wire-borne path safe where `about.open_report` refused paths outright),
                     stats through `to_thread` (ASYNC240 caught the rule before it was a habit),
                     and hands the path to `osopen.hand_to_os` — the answer word is **handed
                     over and accepted**, never that a window appeared; `pick_folder()` asks
                     `ospick.pick_directory()` through `to_thread`, and the Tk root is created
                     and used **on that same worker thread** (Tk's one-thread rule; the event
                     loop keeps answering the socket while the dialog is open). ADR-191 added
                     the same posture at the save door: `save_picture()` asks
                     `ospick.save_picture()` through `to_thread`, the dialog pre-filled with a
                     folded name and no place, and only after it answers does the handler
                     write — cancel is a sentence, an OS refusal is `command.failed`, and bytes
                     the sniffer calls non-pictures are refused before the dialog opens. A pick is
                     **inert**: it writes nothing, cancels to a sentence rather than a refusal,
                     and the only writer of an intent stays `add_source`; all three verbs write
                     no `doc_runs` row, and the `_refuse` log label widened to "press" naming
                     what it now labels; map.py (ADR-170, the map's pure math with no IO: chunk
                     vectors aggregated per path into one unit vector, the cloud projected to
                     unit-ball coordinates by numpy PCA — an honest *projection*, never "the
                     meaning" — cosine links over a floor with a per-node cap and ties broken by
                     path, and truncation at the node cap with the store's `limit+1` honesty;
                     the cosines are **clamped to [-1, 1]** where they are born (ADR-172: float
                     answered a near-twin self-dot as 1.0000000000000004 against a real 250-file
                     corpus, and `DocumentsMapLink`'s `le=1.0` — which states the theorem, not a
                     preference — faulted the whole map; the clamp lives in the math, the
                     validator stays as the honest receipt);
                     degenerate postures answered, not errored, identical vectors and all);
                     scheduler.py (ADR-165, the night clock on `dream/scheduler.py`'s exact bones:
                     `_arm`/`_loop`/`_sleep_until`, `_IDLE_RETRY_S = 120 s`,
                     `_SCHEDULE_POLL_S = 30 s`, `_CATCHUP_GRACE_S = 900 s`, the same `now`/`to_utc`
                     app-clock pair. It arms only when the launch read `[documents].enabled` **and**
                     `[rag].enabled` with a schedule set — the three stand-down postures are logged,
                     never silent — and no settings patch arms it, because an unattended walk of
                     the person's file tree is authorised at launch and by restart, not
                     mid-session;
                     `documents.schedule`/`idle_only`/`catch_up` are live and land through
                     `apply_config`, which re-arms and repaints through the service, so the panel
                     answers "when will this run?" with the new time the moment the hour box
                     applies. A fire awaits the panel's own `index` for every declared root in
                     declaration order — same single-flight slot, same refusal sentences, no second
                     path to the collection — and writes one v14 `doc_runs` row per fire *including
                     fires that refused everything*, because that row is what the grace window and
                     the once-per-launch catch-up read. A busy machine defers rather than skips (the
                     idle probe AND a press-held slot both gate the fire); a missed night is made up
                     once with a consumed-once note; `stop()` severs the clock's await but never
                     interrupts the walk thread and writes no row. The clock publishes no frame of
                     its own — it stamps its six fields onto the service's paint through the hook
                     above, so `documents.state` keeps exactly one author);
                     search.py (ADR-163, the sentences the model reads when it asks its own
                     documents question: `search_documents` embeds the query once through 161's
                     embedder, searches through 160's transport, and renders **whole chunks**
                     best-first with the path, ordinal and score per hit and the score vocabulary
                     justified by measurement (strong real hits 0.55-0.70, random vectors
                     0.03-0.06, over this machine's own 49-point collection), 5 hits by default
                     and 8 at the schema's ceiling — arithmetic that keeps the common call under
                     the house 12 000-character result cap; `status_report` composes
                     `availability()` with the store's counts and **names the refused files** in
                     the extractor's own sentence, never a file dump and never an uncounted count
                     painted as 0. Every failure state — no payload, no collection, a down
                     database, a search refused mid-call, an empty collection — answers a
                     sentence with `failed=True`, never an exception; the injection law and the
                     pointer to the status tool travel **inside the result text**, because that
                     is the only copy of the fact the model cannot lose);
                     selftest.py (ADR-164, the
                     question a build asks about a payload it cannot see inside: a one-page PDF this
                     module writes and reads back through **both** extractor routes — in-process and
                     through the `spawn` guard, because a spawn child of a frozen exe re-enters the
                     entry point — plus one sentence embedded and its width checked against
                     `EMBEDDER_DIMENSIONS`, every failure a `code` and a `detail` rather than a raise,
                     so `package.ps1` and `portable-probe.mjs` fail on a sentence they can print).
                     Since ADR-162 the app reaches this package through `service.py`, and the
                     writer is still a person pressing index in the Documents panel; since ADR-163
                     the reader can also be the model, through the two `agent/builtins.py` tools
                     that close over **the same one service** — the model and the person read the
                     identical store rows. The `documents` and `documents --self-test` CLI route
                     stays what it was: a packaging gate rather than a feature
  diagnostics/
    logging_setup.py redaction filter + rotating file handler + console (shipped)
    health.py, doctor.py                                          (M7)
```

Boundaries that must not be crossed:

- The UI imports nothing that talks to Strata. Only `server/` speaks HTTP to the model.
- `llm/` knows nothing about tools, memory, or the UI. It yields typed deltas.
- `agent/` is the only place that decides to call a tool, and it must go through `permissions/`.
  A call becomes an effect in exactly one place — `agent/tools.py`, after the policy has decided
  — and the frames it publishes are the same whether it ran or was refused. `mcp/` starts
  processes — or dials an address, for a `streamable-http` row (ADR-133) — and reports what they
  advertise; it never decides whether a call should run. The UI
  answers a card and never calls a server.
- `store/` is a listener, not an owner: the runtime hands it one frozen `TurnRecord` per
  finished turn, and startup hands the UI what it reads back. It never decides what the
  next prompt contains, so a broken disk cannot corrupt a live conversation.
- `store/memory.py` is consulted, not owned. The runtime asks a hook what this turn should be
  told (`settings.recall_for` builds it) and answers to the store only through `agent/builtins.py`
  or a socket command — so a memory bug costs a turn its context, never its answer, and the
  explorer never writes from the page: every control sends a command and repaints from the
  `memory.state` that answers it.
- `voice/` never calls the LLM directly; it drives the same `agent/` API the UI uses.
- `shell/` runs a command; it never decides whether one may run. Whether the tool is *offered* is
  `__main__.py`'s reading of `[shell].enabled` plus what discovery found, and whether a call *runs*
  is `permissions/`'s — `shell/` contains no policy, no path allowlist pretending to be a boundary,
  and no entry point anything but the tool handler can call (ADR-034). The UI toggles whether the
  next command is visible and never sends a command.
- `dream/` has no tool, shell or permission surface to reach: the package imports `llm/`,
  `store/` and `events.py` and nothing else, which is a structural fact rather than a runtime
  check (ADR-026). It writes no memory of its own unless `auto_commit` is on, and even then a
  candidate that collides with something the user said is parked. A parked row **cannot be accepted
  from the journal** (ADR-125): the memory layer already retires an inference that arrives after a
  fact the person stated outright, so an accept written there would store a memory superseded on the
  way in and leave the journal claiming a decision about nothing — the handler refuses it with a
  sentence, and the panel's one control on such a row records a refusal and writes nothing. A
  candidate that cites no message in the record is **dropped by the stage that made it** (ADR-126),
  counted in that stage's report line, and never reaches a person as a row to decide; the one stage
  allowed to cite nothing is `summarise`, which restates memories already held and says so on the row.
  Which of the two a row came from is the `stage` column the pipeline writes, not the `kind` label the
  model chose for its own answer. The UI
  accepts a proposal and never writes one: every control sends a command and repaints from the
  `dream.state` that answers it.
- `jobs/` owns a clock and a run row, and nothing else. It asks `agent/` for a turn
  (`TurnRuntime.submit_job`) and gets the same tool registry, the same five permission checks and
  the same approval cards a typed turn gets — the package imports `agent/`, `config.py`,
  `events.py`, `server/bus.py` and its own `recurrence.py`, and has no `llm/`, `permissions/` or
  `store/memory.py` import to reach — and that absence is **pinned by a test**
  (`test_the_jobs_package_reaches_no_model_permission_or_memory_import`, which walks the package's
  own files with `ast` and resolves relative imports, so `from ..llm.types import …` could not pass
  it). Not a runtime check: nothing consults a table while a job runs. The point of pinning it is
  that the claim survives the next edit instead of depending on someone re-reading the file
  (ADR-045). It writes no memory, and a job turn never enters the conversation: no in-memory
  history, no row in `messages` (§4). The UI defines a job and never arms a clock —
  `[jobs].enabled` is read at launch, and every control sends a command and repaints from the
  `jobs.state` that answers it.
- The help site is **documentation, not data** (ADR-059). Nothing about the person is in those files,
  which is what lets them be opened without a token and read from the file manager; if a page ever
  grows a value read from the store, the whole arrangement has to be reconsidered. The page holds no
  Tauri capabilities and cannot open a browser, so the request travels as `{ type: "help.open" }` with
  no argument, and the sidecar decides which file that means. `scripts/help-site.py` generates the
  settings reference from `describe()` at build time — nothing at open time generates or downloads
  anything, so what a person reads is what was tested. In a package the folder sits at
  `maximus-backend\help`, beside the executable, because that is where `helppages.help_roots()` looks
  once there is no source tree to fall back on; `scripts\package.ps1` runs the generator as a build
  step and then refuses a bundle that lost a page, a stylesheet or the index.
  The generator then reads the **hand-written pages back** — fourteen as of 2026-11-11, `map.html` the
  newest (ADR-176 moved the map out of `documents.html` into its own menu) — and fails on what is measurable about
  them: a link to a page that is not in the folder, an `#anchor` with no `id` behind it on the page that
  receives it, a page whose bar is missing a page the site has, a page that loads neither the stylesheet
  nor the script, a dotted path in `<code>` that is not a setting this build has, a setting the reference
  never describes, and a setting with no sentence written for it. The anchor half is ADR-072, and it
  exists because the file half was already checked: a link to `privacy.html#attached` in a page with no
  section called `attached` lands the reader on the right page one screen above the answer, which reads
  as a working manual from where they were sitting.
- The Three.js render loop reads a small immutable state snapshot; it never awaits I/O.

## 3. The event contract

One envelope in both directions. Versioned, ordered, and explicit about termination.

```jsonc
{
  "v": 1,
  "seq": 148,                       // monotonic per connection; clients detect gaps
  "ts": "2026-10-12T16:40:03.112Z",
  "type": "token.delta",
  "turn_id": "t_9f2c…",             // present for anything turn-scoped
  "request_id": "r_71ab…",          // correlates with a Strata request
  "payload": { }
}
```

### Client → backend

| Type | Payload | Milestone |
|---|---|---|
| `turn.submit` | `{text, client_turn_id?, attachments?}` | M1 — grown since M1: `text` is 1–32 000 characters, `client_turn_id` lets the window pair an answer with the draft it sent, and `attachments` carries the ids `POST /api/attachments` returned (at most 4). There is **no `mode` field** — the command model forbids unknown keys, so the `mode:"text"` this cell printed would have been refused; the 2026-11-12 audit found the cell stale, not the wire |
| `turn.cancel` | `{turn_id, reason}` | M1 |
| `health.refresh` | `{}` | M1 |
| `llm.test` | `{}` | added 2026-10-21 (ADR-076) — probe the endpoint these settings name, and answer in an `llm.tested` frame. **No fields, and deliberately no URL, model or key**: the probe can only describe what this process is already configured with, so a panel cannot aim it at a server the person never saved |
| `rag.test` | `{}` | added 2026-11-16 (ADR-196) — dial the vector database's configured address, and answer in a `rag.tested` frame. **No fields, and deliberately no host, port, collection or key**: ADR-076's law restated at the second door — the only address ever dialed is the one in `[rag]`, and the frame spells it back so the person can see which address that was |
| `conversation.new` | `{}` | M7 — closes the conversation this store is appending to and opens the next one. There is deliberately **no `title`** field: nothing in this build reads `conversations.title`, so an input for it would be a control that changes a value nothing displays. Nothing is deleted, and nothing on this path *can* delete: the rows stay where they are, the store stops appending to the old conversation, and the closed one becomes what the consolidation pass reads — which is the only reason the button exists |
| `voice.start` / `voice.stop` | `{device?}` / `{}` | M3 — the only way a microphone opens; `voice.mute` and `voice.ptt.*` were planned and are **not** implemented |
| `voice.interrupt` | `{}` | added 2026-10-23 — stops the sentence being read aloud, and nothing else. **No `device`, no `turn_id`, no fields at all**, because the command is about neither a device nor a turn: the capture path stays open, the answer stays on the screen, the conversation does not move. `VoicePipeline.interrupt()` answers whether there was a sentence to stop and publishes nothing when there was not, so asking for quiet in a silent room is not a failure. The state the chip lands back on is the one `speak()` saved before the sentence — not a new one, which is why the diagram below needs no new edge |
| `approval.decide` | `{approval_id, decision:"allow"\|"deny"\|"allow_session"}` | M4, shipped — there is deliberately **no `scope` field and no tool name**. `allow_session` (added 2026-10-16) opens a grant for the tool the *pending request* names, for the rest of this process, and nothing wider; the answer to a card that already closed grants nothing. The permanent way to pre-approve is still an entry in `[permissions].allow`, made while not being asked — in the file, or staged from the tool's row by `mcp.grant_tool` (ADR-108) |
| `approvals.revoke` | `{tool}` | added 2026-10-16 with the session grant — the exact name the panel is showing, never a pattern. The answer is the whole remaining `approvals.state`, so every window's panel agrees |
| `settings.update` | `{patch}` | M2, amended by ADR-051 — a patch naming a **restart-required** path is no longer refused: it is *staged*, written to the overlay so the next launch uses it, while this process keeps reporting the value it started with. A patch naming one of the four `REFUSED_FIELDS` (`server.bind_host`, `server.allowed_origins`, `server.port`, `paths.data_dir`) is still refused by name, staged or not — see `docs/SECURITY.md`. A row whose value is a list of words — the two phrase lists, the two tool-server lists and the three `permissions.*` lists — takes **either spelling**: a JSON array, or comma-separated text (`"maximus, maximum"`), which is what `config.toml` and `MAXIMUS_MCP_SERVERS`/`MAXIMUS_ALLOWED_ORIGINS` already write and what the panel's box holds. Blank entries are dropped, and which rows are lists is read off the schema (`settings.is_sequence`, the same walk `options_for` does) rather than from a list kept in two places — ADR-057, whose bug was a box that showed `["maximus"]` and sent that string to a `tuple[str, ...]` |
| `settings.restart` | `{}` | added 2026-10-18 (ADR-051) — the only way a staged plan becomes real. Refused when nothing is waiting, which is the only thing between a stray click and a restart loop. Nothing on this path restarts by itself: the answer is a `settings.restarting` frame, then the sidecar exits with 3 and the shell relaunches it |
| `memory.list` | `{query?}` | M5, shipped — browse when `query` is empty, search when it is not. The answer is always a whole `memory.state` |
| `memory.remember` | `{value, kind?, subject?, predicate?}` | M5, shipped — `origin` is **not** on the wire: the handler fixes it to `user`, because provenance is the column the whole memory design depends on. The optional pair says *what the note is about*; without it the note is stored faithfully and never compared to anything |
| `memory.correct` | `{fact_id, value}` | M5, shipped — one revision per changed field, with the actor recorded |
| `memory.forget` | `{fact_id}` | M5, shipped — a real delete; the value goes and a tombstone stays |
| `memory.resolve` | `{conflict_id, keep_fact_id?, resolution}` | M5, shipped — pointing at a fact rather than at an `a`/`b` slot. Omitting `keep_fact_id` means *both stand*, which is an answer and not a shrug |
| `dream.run` | `{dry_run?}` | M6, shipped — an explicit request, not the schedule: it runs whether or not `[dream].enabled` is on, because switching the pass off stops the clock rather than making "run it now" a command that does nothing. `dry_run` defaults to **true** on the wire, so the button that changes something has to be the one a person pressed on purpose |
| `dream.cancel` | `{job_id}` | M6, shipped — sets a flag the pipeline reads at the next stage boundary; the checkpoint stays, so a later run resumes. A job that is not the one this process is running is refused in the log and the journal repaints anyway |
| `dream.decide` | `{proposal_id, decision:"accept"\|"reject"}` | M6, shipped — `origin` is **not** on the wire: the handler fixes it to `dream` when it writes through `MemoryStore.remember`, so accepting a machine's inference can never be recorded as something the user stated. A row that already has a decision is not decided twice — measured by `journal-probe`, which has to send the second one **by hand**, because a decided row is gone from the snapshot and the page has no button left for a question that has been answered |
| `dream.list` | `{}` | M6, shipped — asks for the whole journal snapshot; the answer is a `dream.state` |
| `job.create` | `{name, base_prompt, frequency:"minute"\|"hour"\|"day"\|"week"\|"month"\|"year", every?:1..1000, start_at:"YYYY-MM-DDTHH:MM", recurring_prompt?}` | added 2026-10-17 — the brief's own pair of prompts: `base_prompt` runs the first time **and every time when `recurring_prompt` is empty**, which is the difference between "no second prompt" and "a second prompt that is blank", and the empty string is what says so. `start_at` is **local wall clock with no offset** — it is what someone typed into a date control on this machine — and the validator *parses* it rather than pattern-matching, because `2026-02-30T09:00` matches the shape and is not a time. `every` (ADR-046) is how many of the unit lie between two occurrences, so `minute`+`15` is a quarter hour and `week`+`2` is a fortnight; **absent means 1**, which is what every job written before the field meant, and it is bounded at both ends because a count of zero is an occurrence every instant. Nothing here can make a job run now: that is `job.run`, so a start time ten seconds away does not race a button nobody pressed |
| `job.update` | `{job_id, name?, base_prompt?, recurring_prompt?, frequency?, every?, start_at?, enabled?}` | added 2026-10-17 — a **patch**: absent fields stay as they are, so a stale window cannot undo an edit a fresher one just made. Clearing the recurring prompt is `""`, never `null`, which means "leave it alone". `every` is patched **on its own**, not as a pair with `frequency`: the count is the person's and was not the thing they touched, so moving the unit from `minute` to `day` leaves the count and the panel reads "every 15 days" — which is what they asked for by moving that select. Editing a prompt does not rewrite the run log: what ran last week ran with last week's prompt |
| `job.delete` | `{job_id}` | added 2026-10-17 — the only destructive command in the set, and the person's own. The run rows belong to the job and go with it (`ON DELETE CASCADE`); the conversation those turns took part in is untouched, because those rows live in `messages` |
| `job.run` | `{job_id}` | added 2026-10-17 — run it now, and get the same run-log row a scheduled run writes with `requested_by: "user"` and `scheduled_for` empty. It cannot create a job, widen what a job may do, or run one the clock is holding back |
| `job.cancel` | `{run_id}` | added 2026-10-17 — stops the run that is in flight; the row stays, labelled `cancelled`, with whatever answer arrived before the stop |
| `job.list` | `{}` | added 2026-10-17 — asks for the panel's paint; the answer is a `jobs.state` |
| `queue.add` | `{prompt}` | added 2026-11-25 (ADR-202) — the composer's **Send to jobs queue** button: one prompt becomes a background worker's whole turn, answered in **a conversation of its own**, never this one. **One field, 1..8 000 characters** — the scheduled job prompt's own bound, because this text *is* the task and only the worker's instructions wrap it — and **no name, no schedule, no conversation choice**: the row enters the conversation queue, takes a seat under `[jobs].queue_workers` when one is free, and waits `paused` when none is. What this family cannot do is widen what a worker may do: the worker gets exactly this build's permissions and enabled skills — the same registry, the same five permission checks, the same approval cards as a typed turn — and the seat ceiling is a settings row patched like any other live knob, never something `queue.*` can raise |
| `queue.cancel` | `{queue_id}` | added 2026-11-25 (ADR-202) — stop one queue job; the row stays, labelled `cancelled`, because the record of the attempt survives the stopping (`job.cancel`'s law at a second table). A running row is stopped **at the turn** — the same cancellation a Stop button drives, by the row's own turn id — and its ending is written by that turn's record, not by hand here: whoever reaches a running row first writes its ending. A `queued` or `paused` row simply leaves play. An id this process cannot stop is logged, and the repaint answers anyway |
| `queue.remove` | `{queue_id}` | added 2026-11-25 (ADR-202) — drop a row **and the worker conversation it filed, together**: §6's real delete wearing a second entry point — the queue panel instead of History. The conversation goes **first** and through the store's own delete (the active conversation refused, attachment copies cleaned), and a refusal there keeps the row standing too: a row whose conversation is gone is a panel row whose press leads nowhere, and a transcript no row points at is the orphan the delete law exists to prevent. A `running` row is refused this until it is cancelled, and the refusal sentence rides back as the repaint's `problem` rather than leaving a dead-looking button. Two clicks in the panel before this is ever sent |
| `queue.list` | `{}` | added 2026-11-25 (ADR-202) — asks for the queue panel's paint; the answer is a `queue.state`. Every `queue.*` command, accepted or refused, is answered with a fresh `queue.state` rather than an acknowledgement — every surface's law restated at the newest door — and when the engine is absent (the store could not be opened) that frame answers with `problem: "this build has no conversation queue"` instead of silence |
| `skill.create` | `{name,prompt,summary?,source?,conversation_id?}` | added 2026-10-17 — one instruction, written to `skill_<16 hex>.json`. `name` is required and ≤ 80 characters; `prompt` is required and has **no length bound** (ADR-094) — a missing prompt is refused in words rather than stored empty, because an empty standing instruction is a row that does nothing and looks like one that does. The bound that exists is on the **turn**, not on the frame: `[skills].max_context_chars` decides whether an instruction reaches the model, and `skills.state` carries `injected`/`omitted` measured against it. **`source` is on the wire here and deliberately not on `memory.remember`**: provenance for a memory is a fact the handler knows (`user`), while provenance for a skill is a fact about *which control was pressed* — `manual` from the write form, `conversation` from confirming a proposal, and the conversation's id rides with it so the row can say which conversation it came from. A frame the command model refuses never reaches the directory, which `tests/test_server_ws.py` measures from the file listing rather than from the reply |
| `skill.update` | `{skill_id, name?, prompt?, summary?, enabled?}` | added 2026-10-17 — a **patch**, for the same reason as `job.update`: the checkbox on a row sends `{skill_id, enabled}` and nothing else, so a window holding a stale copy of the prompt cannot rewrite it. `enabled` is the activate/switch-off control, and it is the only field the panel sends on its own; the file stays on disk either way, because switching a skill off is not deleting it |
| `skill.delete` | `{skill_id}` | added 2026-10-17 — `Path.unlink`, with nothing behind it: no table, no cascade, no tombstone. An id that is not there is answered with what it might have been, because the person is holding a name they typed or copied and "not found" alone would send them checking the panel instead of the spelling. The panel arms the button on the first click and names `delete <id>.json` on the second |
| `skill.distil` | `{note?}` | added 2026-10-17 — the half the brief called important: the transcript this process is holding is read by the model, and `note` is the person's optional steer in their own words ("what to look for"). It spends one inference call and **writes nothing**: the answer is a `skills.proposal`, and saving it is a separate `skill.create`. Refused before the call when one is already in flight, when a typed turn holds the slot, or when the conversation is empty — each with the sentence the panel shows. There is **no `skill.accept`**, because nothing is pending server-side |
| `skill.list` | `{}` | added 2026-10-17 — asks for the panel's paint; the answer is a `skills.state`. It re-reads the **directory**, so a skill written in an editor while the app runs shows up here; that is why opening the panel sends this command instead of trusting the last frame that arrived |
| `skill.search` | `{query,owner?}` | added 2026-10-25 (ADR-093) — look for skills other people published, by keyword; `owner` narrows the search to one publisher, the one filter that changes what someone decides to install. A search changes nothing and asks for nothing: it does not stage a download, and no result on the list is a skill this machine has. It needs a network call, so it is answered off the socket handler like `skill.distil` is, and the answer is a `skills.search` frame — a refusal comes back as a `note` on that frame rather than as silence, because "the search tool is not on this machine" is a sentence the person can act on and an empty list is not |
| `skill.install` | `{source,skill}` | added 2026-10-25 (ADR-093) — fetch one named skill from one named repository and hold it as a skill switched **off** (`source: "downloaded"`), whose full text the panel shows; third-party instructions do not become standing instructions by being downloaded, and activating one is a separate act. The two fields are the pair the search returned, unchanged, and they are bounded here and checked again at the fetch because they become the arguments of a command line: this build spawns the fetcher without a shell, so there is no string to break out of and what is left to guard is the argument boundary — a value that begins with a dash, or carries whitespace or a control character, is refused before anything is spawned. The fetch happens **before** the record is written, so a repository that does not exist costs nothing: no row appears, no file is written, and the refusal is the only thing the person sees. The answer is a `skills.state` repaint or a `skills.rejected` |
| `skill.update_source` | `{skill_id}` | added 2026-10-25 (ADR-093) — re-fetch a downloaded skill from the repository it came from. Named `update_source` rather than `update` because it is a different act from `skill.update`: that one changes the person's own text, this one replaces it with somebody else's newer text — and the two must not have the same effect on whether the skill is in effect, so an update that changed the text **switches the skill off** and says why, because the text the person read is no longer the text on disk. If the upstream file is byte-for-byte what this machine already installed, nothing is written and the panel is told it is already current |
| `about.refresh` | `{}` | added 2026-10-21 (ADR-071) — asks the process what build it is. The answer is a published `about.state` rather than a return value, like every other command here, and the reading happens off the socket: answering it means four manifests, one markdown report and — on a checkout — three questions to git |
| `about.open_report` | `{}` | added 2026-10-21 (ADR-071) — hands the licence report to the operating system. **No arguments**: the path is chosen by the backend from the two names a build can carry (`THIRD-PARTY-NOTICES.md`, then `LICENSES.md`), for the same reason `help.open` takes none — the webview is granted **zero** Tauri capabilities, so there is no native dialog for a page to reach, and a client-named path would be a page naming files this app opens |
| `help.open` | `{}` | ADR-059 — ask for this build's help index to be opened in the person's own browser. **No fields, and that is the whole design**: the alternative — a command carrying a URL — would put this process in the business of opening whatever address a client names, on a socket that any loopback process with a token can reach. What is opened is decided by the backend, from a directory this build ships with, and the only thing the client gets to decide is *whether*. It is a command rather than something the page does because the webview is granted **zero** Tauri capabilities and cannot open a browser by itself; the process that owns the machine can, and it is the one place the address can be trusted. The answer is `help.opened` with the path handed over, or `help.refused` with the reason |
| `thinking.show` | `{shown}` | added 2026-10-24 (ADR-087) — opens or shuts this process's reasoning channel. Deliberately **not a settings field**: a setting is patched by anything that can patch settings — the panel, a TOML file, an environment variable — and this one opens a channel carrying a model's private traces, so it travels as a command, the way opening a microphone does. Sent on every `session.hello` as well as on every press, because the flag lives on the runtime and a new socket must say what its window wants. It is the process's door, not this socket's: a second window pressing it opens the channel for every window on this backend, which is why the window keeps its own filter as well (`reducer.thinkingAsked`) and why the claim a tooltip makes is pinned at both layers |
| `mcp.update` | `{name}` | added 2026-10-24 (ADR-088) — check one tools-panel row against the package index that owns its pin, and take the newest release if there is one. **One name, and nothing else**: no package, no version, no command line, no origin. The row is looked up in this build's own definitions file (a server found in another tool's configuration is refused, not edited), its package and index are read off the pin the file already holds, and the two hosts are module constants. The answer is an `mcp.update` frame, and one update runs at a time per process — the panel's disabled button is a courtesy, not a guard |
| `mcp.set_head` | `{name, allowed}` | added 2026-10-25 (ADR-092), widened 2026-10-31 (ADR-110) — one row's **Head** switch: may this server act while the person is watching. **Live in both directions**, like `mcp.set_limits` and for the same reason: no session is touched, so there is no ordering with a start or a stop to protect, and the answer is in force for the model's next turn. Refused for a name the panel is not showing. The row's `head_exempt` flag decides **which of two keys in `mcp_servers.json` the decision is written to**, and the two have opposite defaults: an ordinary row is named in `head_allowed` when allowed — absence means refused, so a server added next week arrives blocked — while a watched surface (the browser this build assembled, or any server advertising `ControlStatus`) is named in `head_refused` when refused, so absence means allowed. That flag is *asked* of the registry rather than inferred from the name, because exemption is read off an advertisement and the two lists mean opposite things; guessing it writes a decision that matches nothing while the switch on screen keeps saying what it was clicked to say. Since ADR-110 the command answers for **every** row — the exemption became the default rather than an immunity — and the chip's own move now carries both lists |
| `mcp.add` | `{name,transport?,command?,args?,env?,url?,headers?,note?}` | added 2026-10-15 (ADR-036), widened 2026-11-01 (ADR-133) — define a tool server Maximus owns, in Maximus's own file. The one place a new server can be added, and a **human** command: nothing the model can call reaches it, because the model is offered tools, not the socket, and it cannot reach anyone else's configuration either — `~/.claude.json` and `.mcp.json` stay read-only. A definition whose package version floats is refused by the same pin rule that refuses a discovered one, with the reason on the wire: adding a server is not a way around the policy, and its tools still have to be classified to be offered at all. `transport` picks which of the two forms this is — `stdio` needs a `command` and is refused with a `url`, `streamable-http` needs a `url` and is refused with a command line, because a definition carrying a command this build will never run is a mystery for whoever reads the file next — and the endpoint is checked by `discovery.url_problem` before the store writes it and again before the hub dials it, so a cleartext url to a remote host or a credential inside a url is refused twice rather than once. `headers` travel in and are written to the definitions file; nothing sends them back out — the row carries `header_keys` and no more, as `env_keys` always has. The answer is an `mcp.servers` repaint or a `mcp.rejected` |
| `mcp.install_bundle` | `{path?,url?,sha256?,config?}` | added 2026-11-07 (ADR-154) — install an **MCP Bundle** (`.mcpb`: a ZIP with a `manifest.json` at its root) and make it an ordinary server row. Exactly **one source**, and the command model says so before anything is read: the `path` of a file the person chose in the panel's picker, or the `url` a search hit carried (`sha256` rides with the url, `config` answers the manifest's `user_config`) — neither or both is refused with "an install names one source". The unpacker (`mcp/bundles.py`) refuses **before it writes**: size caps on the archive and per member, absolute / `..` / symlink members refused, `manifest.json` required at the root, a `server.type` outside `node|python|binary|uv` refused, and an existing `<data>/mcp_bundles/<name>@<version>` is never overwritten — the tree lands in a sibling temp and is moved into place only once the manifest and entry point check out, and a definitions-file refusal rolls the tree back. What ends up in `mcp_servers.json` is a row like `mcp.add` writes — same name rule, same reserved names, same file — because a bundle is a way to **obtain** a definition, not a new kind of definition, and after the install every existing row control applies to it. Its command line is resolved against this host: `node`, `python` and `uv` become the runtimes this build can find (`tools/uv/uv.exe` ships inside the product bundle on every build since this milestone, and an `uv`-type bundle runs `uv run --directory <unpacked tree>`), a command naming its own program must be a path inside the tree, and a missing runtime is a refusal naming what was looked for. The manifest's signature block is reported as **signed (not verified)**: a `sha256` on the wire checks integrity of a fetched file and nothing more — this build has no publisher to verify against. Like `mcp.add`, a **human** command: nothing the model can call reaches it. The answer is an `mcp.servers` repaint or an `mcp.rejected` |
| `mcp.remove` | `{name}` | added 2026-10-15 (ADR-036) — delete a Maximus-owned server definition. It cannot remove a discovered one, and it cannot remove the row this build assembled itself: there is no entry in this app's own file to delete, and reporting a deletion that never happened would be a lie about a file — that row's control is `mcp.set_dismissed` (ADR-081). Since ADR-154 a row that an MCP Bundle install wrote retires its unpacked `<data>/mcp_bundles/<name>@<version>` tree too, after the server is stopped and only when no kept row still references it: the control that installs is the control that uninstalls |
| `mcp.set_enabled` | `{name,enabled}` | added 2026-10-15 (ADR-036) — stop or allow one server, by name; every declared server takes this, not only one this build wrote. Two kinds of row, and the difference is in **where the decision is written**: a definition this build owns carries its own `enabled` flag, while a server read out of another tool's configuration is switched by recording its name in this app's own file as one it refuses to start — the declaring file is read and never written, because a tool that edits the configuration which grants reach is a privilege escalation with a friendly name (ADR-022). Both directions are attempted **live** and the panel is told which one actually happened: off closes the server now; on starts it now when this process still holds the command line it last ran it from, and says so when it does not — a server this build cannot name waits for the tool servers to start again, and the notice under the list has to say that rather than claim it is up |
| `mcp.set_limits` | `{name,max_concurrent?,min_gap_ms?}` | added 2026-10-25 (ADR-091) — say how often one server may be called, and mean it from now on: a cap on calls in flight at the same moment, and a floor in milliseconds between the moments two calls are allowed to **start**, which is the quantity the far end counts and the one that stays honest when the calls take very different times. `0` on either box means off, and that is the shipped state of every row: a cap of `1` by default would slow a server on the strength of a guess about what its far end minds. It takes effect on the running hub immediately — no restart, no relaunch — because a gate is a number and a queue, not a subprocess, and it is a command rather than a settings field because it belongs to a row, not to the build. Only a definition this build wrote can be limited; a server found in another tool's configuration is refused |
| `mcp.set_dismissed` | `{name,dismissed}` | ADR-081 — take a row this build assembled itself out of the panel, or put it back. The browser server's command line is assembled at startup from a runtime and a browser found on disk (ADR-035), so `mcp.remove` refuses it; what **is** available is the decision behind the row — that this build should stop assembling that command line and stop listing it — and `dismissed: false` records the opposite. It is not a way to hide a server someone else defined and not a way to delete one this app owns: the name is checked against the rows the panel is showing before anything is written, and a row that has a definition of its own is sent back to `mcp.remove`. The surface goes on naming what was dismissed in its `dismissed` field, which is what makes the way back a control rather than a memory |
| `mcp.set_tool_enabled` | `{server,tool,enabled}` | ADR-068 — allow or disallow one advertised tool. One tool, one switch, and the decision is a name in this app's own file — the same shape as `mcp.set_enabled` for a server whose definition someone else wrote. It only ever **narrows** what the model is offered: a tool this command turns on is a tool the server already advertised to a server this build already connected to and already classified, and a tool that failed the classification table, the code-execution rule or its schema stays unoffered with the reason printed beside its switch. `tool` is the name the **server** advertises, not the qualified `<server>_<name>` the model sees: a qualified name cannot be split back apart, because server names may contain underscores |
| `mcp.search` | `{query}` | added 2026-10-22 (ADR-082) — ask the public MCP registry for servers that match a term. One field, and the address is not it: `REGISTRY_ORIGIN` is a module constant, because every other outbound address in this build belongs to a subsystem the operator configured, and a search box that could be pointed anywhere would be the first user-dialled outbound connection in a program whose loopback guard is inbound only. It is a command rather than something the page fetches itself because the webview is granted **zero** Tauri capabilities and its CSP allows no such origin. Nothing is installed by this: the answer is an `mcp.catalog` frame of **drafts**, and the write still goes through `mcp.add` with its pin rule, its name rule and its reserved-name rule intact |
| `mcp.list` | `{}` | added 2026-10-15 (ADR-036) — asks for the server panel's paint; the answer is an `mcp.servers` frame with `applied: ""`, the value that says this paint is only the current state and nothing was just changed |
| `history.list` | `{limit?,offset?}` | added 2026-10-27 (ADR-096) — asks for the history panel's paint; the answer is a `history.state`. `limit` is bounded **1..500** by the command model and defaults to **50**, the same number the store pages at; a frame outside that bound is answered with `command.failed` naming `limit` rather than swallowed, which is measured rather than assumed. Unlike `job.list` and `skill.list`, this one is **not** answered at hello: the list grows for the life of the machine, so it is fetched when the drawer opens |
| `history.delete` | `{conversation_id,limit?,offset?}` | added 2026-10-27 (ADR-096) — the real delete SECURITY.md §6 promised, and the only destructive command here that touches the person's own record. `conversation_id` is matched against `^c_[0-9a-f]{16}$` **before** it reaches SQL or a filename, because the same string is used for both: an id this build never wrote is refused in words, and so is the conversation being typed into — by the store, whatever the row on screen claimed. `limit`/`offset` ride back on the answer so the panel repaints the page it was showing rather than the first one |
| `history.export` | `{conversation_id,limit?,offset?}` | added 2026-10-27 (ADR-096) — writes that conversation out as a markdown file. **No path on the wire, and no `path` field to forge**: the directory is the backend's own (`<data dir>/exports`, from `AppConfig.exports_dir`) and the name is built from the conversation's own date and id, for the same reason `about.open_report` and `help.open` take no arguments — the webview is granted **zero** Tauri capabilities, so there is no dialog for a page to reach, and a client-named path is a string the filesystem has no way to check |
| `history.load` | `{conversation_id,limit?,offset?}` | added 2026-10-28 (ADR-097) — the other half of `conversation.new`: an older conversation becomes the one this **process** appends to, and its rows are painted in every window. Nothing is written and nothing is deleted, and the conversation that was live keeps its rows and stays in the list. The same `^c_[0-9a-f]{16}$` shape check as the delete and the export, and the refusals — an id this build never wrote, or the conversation already being typed into — are read off the store **before** anything is stopped, so a load that was never going to happen costs a running answer nothing. A turn that is in flight is then refused-all-approvals, cancelled and waited for (`cancel_and_settle`), and the shell's running commands are stopped, **before** the append target moves: `_record` files an exchange under whatever conversation is current when the turn *finishes*, so the order is the invariant and not a nicety. A settle that times out leaves the conversation exactly where it was, with a `problem`, rather than moving it halfway |
| `security.list` | `{limit?,offset?}` | added 2026-11-15 (ADR-194) — asks for the security panel's paint; the answer is a `security.state`. The paging is `history.list`'s copied exactly — `limit` bounded **1..500** by the command model and defaulting to **50**, `offset` `ge=0`, an out-of-bound ask answered with `command.failed` naming `limit` rather than swallowed — and like the history list this one is **not** answered at hello: the journal grows for the life of the machine. Deliberately **no window field**: the 30 days is `[permissions].journal_days`, a setting applied at read time, so no page can paint a wider scope than the person configured and the horizon actually used rides back as `since`. One horizon bounds both halves of the answer — the grant journal (`grant_events`, migration v15) and the already-recorded `tool_calls` rows — and it covers the list and the pager total with the same predicate, ADR-192's pager law restated for a second table |
| `mcp.grant_tool` | `{server, tool, granted}` | added 2026-10-31 (ADR-108) — the tools panel's **allow** button on a code-execution row. Stages `<server>:<tool>` into `[mcp].register_tools` and `<server>_<tool>` into `[permissions].allow` through the settings service, and takes both back out when `granted` is false. Refused for a name no server advertised to this process, for a row held back for a reason other than executing code, and for a name `[permissions].deny` already speaks for. **Staged, never live**: both keys are restart-required, so this process goes on refusing the tool and the row says so; the answer is a `settings.updated` frame plus an `mcp.servers` repaint carrying `applied:"grant"`, the fourth value of that field and the one that names which restart the wait is for. `granted:false` is the withdrawal, staged the same way: this process goes on offering a tool the file no longer asks for, and the row's fourth state (`withdrawn`) says so rather than leaving the press looking like a click that did nothing |
| `mcp.set_classify` | `{server, tool, effect}` | added 2026-11-09 (ADR-157) — the tools panel's **tier picker** on every tool row, the writer `[mcp].classify` never had. Stages one qualified key `<server>:<tool>` into the table through the settings service — the bare spelling is refused because it would classify every server that ever advertises that word. A tier and not a switch: the tier is what each call is decided against, so `read-only`/`reversible-write` run card-free, `destructive` asks every time, `code-execution` is still refused until the grant pair names it, and `unclassified` stays refused while recording that the effect is unknown by assertion. `effect:null` takes **this app's own** line back out — a take-back of a line this app never wrote is refused, because what refuses the tool is then the shipped table or the missing verdict, and this control does not edit those. The five are a frame-boundary Literal, so a sixth spelling answers `command.failed` naming the five without echoing the page's word back. Refused for a tool no connected server advertised to this process. **Staged, never live**, exactly like the grant pair: the line goes to `settings.json`, not to this process's table, and the row keeps its refusal — or its verdict — until the assistant restarts, answered by a `settings.updated` frame plus an `mcp.servers` repaint carrying `applied:"grant"` |
| `documents.list` | `{root?, query?}` | added 2026-11-09 (ADR-162) — asks for the Documents panel's paint; the answer is a `documents.state`, and with `root` set additionally that root's `documents.files`. The file list is **asked for, not carried**: it is a 500-row page of a table that mutates during a walk, and unlike the memory/jobs/skills surfaces the socket cannot know which root the person is about to open. Opening the drawer sends `root:""` — surface only. The first such ask **per process** also spawns one `availability()` read of the vector database, because the "is the collection reachable" sentence is worth paying a socket for exactly once per launch and no later panel open repeats the payment; the answer rides the next `documents.state` in its `database` field. `query` (added 2026-11-10, ADR-167) is the **folder-agnostic search**: with a non-empty needle the page is every root's rows whose stored path contains it — the corpus is one collection, so there is no folder to scope to and the `root` half is ignored — matched by SQL `LIKE` with the needle's own `%`/`_`/`\` escaped (a person typing `report_2024` means the underscore), the same 500-row page and `truncated` sentence as a root's page, and the frame carries `root:""` plus the `query` echoed so the heading states what it is a page of |
| `documents.add_source` | `{root}` | added 2026-11-09 (ADR-162) — stands a directory up as a corpus root: a **standing intent** in `doc_sources`, not a run. Adding walks nothing; the two directory checks (is it a directory, can it be opened) are answered with sentences and never exceptions, and a re-add of a root already stored is one intent, not two rows. ADR-161's corpus law travels with the command's own comment: adding a root is permission to **read**, and nothing under it is created, moved, renamed or rewritten by anything this panel then does |
| `documents.remove_source` | `{root}` | added 2026-11-09 (ADR-162) — withdraws the intent: the source row goes, its `doc_files` rows cascade with it, and the collection's points for that root are deleted by payload filter. This is the one deletion the layer is allowed to make, and it is a deletion of **derived data only** — the person's own correction, quoted verbatim in ADR-161's ROADMAP row ("the throwaway is the collection in qdrant. don't delete my stuff"), is what pins the shape: nothing under `root` is opened for anything but the walks that were already allowed. When the database refuses the point delete the rows still go — the refusal is a count and a sentence on the next surface (`problem`), because rolling the store back over a database that will not answer would leave rows whose vectors a later walk reports as orphans |
| `documents.index` | `{root}` | added 2026-11-09 (ADR-162) — walks one root: read what changed since the last walk (sha256 per file, ADR-161's incremental rule, measured re-walking 192 files in 2.15 s when nothing moved), split, embed, write. **One walk at a time** per process: a second request is refused with a sentence naming the root that holds the slot, and `documents.list` then shows `running_root` so the refusal is checkable against the panel. The handler **spawns** rather than awaits — the measured cost of a corpus walk is minutes to tens of minutes (547 s extraction + 16.5 min embedding on ADR-161's benchmark) — which is why the run answers with `documents.progress` frames and a closing `documents.state` rather than a return value, and why the socket keeps answering chat while a walk runs |
| `documents.stop` | `{root}` | added 2026-11-09 (ADR-162) — asks a running walk to stop **at the next file boundary**: a file already being parsed is paid for, and the honest worst-case wait is the extractor's 120 s wall, which ADR-161 measured at 120.11 s on a real 27 MB PDF. The stop flag is polled by the worker, so the command never blocks; `stopping` on the surface distinguishes "asked" from "done", and stopping is an outcome the closing run summary reports (`stopped: true`), not a failure. A root that is not the one walking is refused with both names in the sentence |
| `documents.walk_all` | `{}` | added 2026-11-10 (ADR-166) — one press that walks **every declared folder**: each root goes through the very `documents.index` path above, in the panel's own `list_sources()` order, so the single-flight rule, the preflight sentences and the corpus law are identical to a row press. The payload carries **no root** — the folders to walk are the ones the person already declared, so the press can never name a path nobody added; with nothing declared the refusal is the night clock's own sentence, `no folder is declared in the Documents panel — nothing to walk`. A Stop ends the **whole sequence**, not just the walking folder — the deviation from the fire, which keeps its loop because a severed fire is a disconnect and not a Stop, is pinned both ways; refused and fatally-failed roots do not end it. A press writes **no `doc_runs` row**: the ledger's only writer stays the clock (ADR-165's deviation, still standing) |
| `documents.update_file` | `{path, query?}` | added 2026-11-10 (ADR-167) — re-walks **one file** the panel already shows, so editing one document costs one file, not a folder walk. `path` is the store row's key, not a typed path: naming a file this index has no verdict on is refused with `… is not in the index here — press index on its folder first…`, the 166 no-root law restated for one row (a press can only act on what is already declared). It then runs the folder walk's own machinery — digest first, `unchanged()` honouring the incremental rule (a `failed` row retries), delete-before-upsert via the same `_index_one` — and claims the **same single-flight slot**, under the file's root as read from the store row, so `running_root` and the started/finished frames name the root and `path` names the file. A one-file run has no stop half: one file has no file boundary left to stop at, and the closing frame answers `finished` when the parse lands. No retirement (that statement belongs to a root walk), no `doc_runs` row (the ledger keeps its one author). Afterwards a fresh page rides back on `documents.files` unasked — the acted-on row repaints from the new verdict — and `query` (the page the press was made from, echoed by the panel) picks **which** page: the search's, or the root's own when it is empty |
| `documents.remove_file` | `{path, query?}` | added 2026-11-10 (ADR-167) — forgets **one row** and deletes **that path's points**; the file on disk is never in reach, the same derived-data-only law as `documents.remove_source`, armed twice in the panel before sending. Keyed the same way as the update (store row or refusal). Ordering is the named deviation from the source removal: there the cascade cannot fail and the socket can, so the rows go first; here both halves are the call's to attempt, so the **points go first** and a refused delete leaves the pair exactly as it was — row and vectors both standing, with a sentence naming that nothing went. Success clears the process's point count (nobody has counted the collection since its vectors moved) and rides the same fresh `documents.files` page — `query` again picks which page repaints. It claims no slot (the delete is idempotent by payload) and asks no switch (cleanup of derived data is what a person whose retrieval is off may still need — `remove_source`'s reasoning) |
| `documents.map` | `{max_nodes?, query?, layout?, min_cosine?}` | added 2026-11-11 (ADR-170); widened 2026-11-11 (ADR-174); widened again 2026-11-11 (ADR-178); the DEFAULT moved 2026-11-12 (ADR-180); the cap's DEFAULT moved 200→1000 2026-11-13 (ADR-181) — asks for the **corpus as geometry**: the answer is one `documents.map` frame plotting one star per indexed **file** (the collection holds chunks; `rag/map.py` aggregates each path's chunk vectors into one position; since ADR-180 the default projection first gathers the files into HDBSCAN **communities** drawn as galaxies, and in that posture the cosine links stay **inside** a galaxy — the other three projections keep 170's cross-cloud web untouched). The payload carries **no root and no path** — the corpus to plot is the corpus already declared, 166's rootless `walk_all` law restated — and `max_nodes` is a display cap, never a filter: the frame answers `truncated` when it bites — and since ADR-180's paging fix it bites in exactly ONE place, `rag/map.py` over the FULL row page: the ask always pages every row the store has (searched or not), so the cap is a DRAW ceiling and the store's `limit+1` door stands open; the acceptance tier caught the old split — a partition fed the recency page answered different galaxies per posture, which the size-canonical ids exist to forbid. A read of derived data, so it asks no switch (`remove_file`'s reasoning widened); it claims no slot but still **meets** one — a scroll racing a live walk would map a collection mid-write, so a running walk is met with the same single-flight sentence every other press gets, and the map arrives only over a still corpus. The availability door is the walk's door with the walk's one exception: `collection_missing` answers the **empty map with `points: 0`**, because "plot what the collection says" over nothing honestly IS nothing. ADR-174 widened the ask without widening the read: `query` carries the person's keywords (max 400 chars — `search.py`'s law, a pasted document goes through the indexer), embedded sidecar-side by the SAME cached nomic query session the model's `documents_search` uses, and `layout` names the projection (since ADR-180 `galaxies` is the **default** — the clustering's communities placed as galaxy clusters over UMAP coordinates — with `pca`/`tsne`/`umap` beside it; `galaxies`/`tsne`/`umap` ride `[rag]`-extra cargo behind lazy import doors — a build without them answers a refusal sentence naming the extra, never a silently different picture, and a collection below `NEIGHBOUR_MIN` files has no galaxy to find: the frame then honestly echoes the `pca` that drew). ADR-180 added **no parameter** — it moved only the value an untouched press carries. ADR-181 added none either and widened no read: `max_nodes`'s default rose to **1000** on the person's ask, verbatim — "i want he default cap value to be raised from 200 to 1000" — with `le=2000`'s ceiling and the box's `max="2000"` standing, because the ask raised the DEFAULT and not the bound; and `min_cosine`'s door default was **deliberately not moved** with the panel's — the box now OPENS at the person's typed draft `0.55`, while the door keeps the `None` shrug, because the door's number is what an EMPTIED floor box means: 178's honest exit, empty box = no floor, survives only while that absence lives at the door. ADR-178 widened the same read once more, and widened nothing else: `min_cosine` is a cosine floor **the person types** — `Field(ge=-1.0, le=1.0)`, 172's theorem at the door the person types into, `None`/absent meaning no floor — applied between rank and cap, and inert without a ranking. It joins the ask, never a new command: 174's no-floor law stays exactly where it was, because the machine chooses no threshold and this field only carries the one the person chose. Keywords over a missing collection are still the empty map, keywords unembedded |
| `documents.open_file` | `{path}` | added 2026-11-11 (ADR-170) — hands **one indexed file** to the operating system's own file association (ShellExecute via `os.startfile`, the helper `osopen.hand_to_os` shares with the help's report button): the extension-to-application binding is the person's machine's, and no table of ours second-guesses it. `path` rides the wire, and what makes that safe is in the store, not on the wire — the path must already be a row this index created, `update_file`/`remove_file`'s keying word for word, so the openable set is exactly the corpus the person declared; `about.open_report` refuses paths outright for the worry this keying answers. A row whose file left disk answers after exactly one `stat` (kept off the event loop); the verb never reads, writes, moves or deletes the file's bytes — it hands the PATH to Windows and stands back, the corpus law spoken by a third verb. No slot (the hand-off is milliseconds), no switch (opening is not retrieval), no `doc_runs` row (the ledger keeps its one author). Success answers `documents.progress` with the **hand-off** sentence — the request was handed over and accepted, never that a window appeared, nothing in this process can observe that — and a refusal is its sentence, like every other door here. Person's press only: no model-side verb exists, and no test or probe may ever press a ball |
| `documents.pick_folder` | `{}` | added 2026-11-11 (ADR-172) — asks the sidecar to open **the person's own native folder dialog** (`ospick.pick_directory`) and report the path chosen, replacing the typed-path box in the panel's add form: the whole point is that nobody copy-pastes a path. The ask carries **no fields at all** — the dialog is what knows the filesystem. Both halves of why the page cannot ask this itself are measured, not assumed: `app\\src-tauri\\capabilities\\default.json` grants the webview zero Tauri permissions, and Chromium hands a folder pick over as `File` objects with **relative** names — an absolute path never leaves the page — so the dialog, like `documents.open_file`'s hand, lives on the sidecar side. It claims **no slot and asks no door**: a dialog asks the OS for a path, not the collection, and `add_source` has no walk door either — refusing a dialog mid-walk would be the card-that-lies shape of 099 at OS scale. The handler **spawns** rather than awaits: `askdirectory` blocks its worker thread until the person answers, and the socket must keep answering chat behind the dialog. The pick **writes nothing**: it is inert until the person's own `add this folder` press, which rides `documents.add_source` unchanged — the browse button is an easier way to name a folder, not a new write path. Person's press only: no model-side verb exists, and **no script may ever press the button** — the dialog is a native OS window outside the webview that CDP cannot see, let alone dismiss, 170's ball law restated at OS scale; every scripted tier patches the dialog at `ospick`'s door |
| `pictures.save` | `{data, suggested}` | added 2026-11-15 (ADR-191) — the `save…` button on the enlarged picture view: the sidecar opens **the person's own save-as dialog** (`ospick.save_picture`, the same ADR-172 door) and the write lands at the path that dialog answered. **No path is ever on the wire**: the command's two fields are the base64 — its `max_length` derived from the same 2 MB `MAX_RESULT_IMAGE_BYTES` ceiling the picture arrived under — and a *name* suggestion, folded by `_safe_filename` until every separator is stripped, so a suggestion can name a file and never a place. Bytes the one sniffer calls non-pictures are refused **before any dialog opens** (a fake recorder proves the door never opened); a closed dialog answers `path: ""` and a plain sentence — closing a dialog is what closing one means — and an OS write refusal answers `command.failed`. Person's press only: no model-side verb exists, and **no script may ever press the save button**, the ADR-172 dialog law restated; every scripted tier patches `ospick.save_picture` at its door |

### Backend → client

| Type | Payload | Notes |
|---|---|---|
| `session.hello` | `{backend_version, launch_id, protocol, capabilities[], model, max_context, voice?, tools?, memory?, dream?, jobs?, queue?, skills?, shell?, delegation?, browser?, documents?, mcp?, approvals?, settings[{path,value,source,live,options,option_notes,secret,has_value,patchable,restart_reason,warning,pending,has_pending,help,effective,restore}]}` | sent on connect. `launch_id` names **which process** is answering, so a reconnect can tell a cursor in this bus's sequence from a cursor a dead process drew (ADR-130); it is a label and not a credential. The eight optional surface blocks after `tools?` carry the same absent-versus-present sentence the ones below spell out: **absent** means this build has no such layer at all, and present-but-empty means the layer exists and holds nothing — `memory` is the explorer's paint, `dream` the journal and the schedule, `jobs` the definitions and their run log, `queue` the conversation queue's rows and the worker ceiling this build applies (ADR-202 — absent exactly when the store could not be opened and there are no rows to pump, present-and-empty exactly when nothing has been sent), `skills` the skills this build holds, `browser` what this build can drive, `documents` the corpus roots and what the collection holds (ADR-162 — and the block is present exactly when the capability word `documents` is: **store plus the `[rag]` extra**, and *not* `rag.enabled`, because an off switch is a panel row to read and a missing layer is a drawer that must not open at all), and `mcp` every tool server it knows about, including the ones it refused. A panel that opened blank because it waited for a frame would assert "nothing ran" about files it never read, which is the claim the whole distinction exists to prevent. A row's `options` are read off the `Literal` in the config schema, so a picker cannot offer a value the backend would refuse; `option_notes` marks each one with what *this machine* can do with it (`{"medium": "not downloaded (~1.5 GB)"}`), and `warning` is a sentence about the row's own value when the process cannot act on it yet — both produced by the same functions the startup probe logs, so the panel and the log cannot tell the story differently (ADR-056). `help` is what the setting is for and what changing it costs, written once in `settings_help.HELP` so the panel's bubble and the help site's settings page are one sentence rather than two that can drift; `effective` and `restore` ride **only** on a row whose stored value is a placeholder — `system_prompt` is that setting — where `effective` is the wording this process actually uses and `restore` is the patch value that puts the row back on what the build ships, sent only when the row is not on it now so a control that would do nothing cannot be drawn. `approvals` is the `approvals.state` shape — the grants this process is holding — and it is read from the ledger at hello time rather than remembered from an earlier frame, which is what lets a window that opens mid-session see and revoke what it is inheriting; it is **always re-read at hello**, so a hello from a restarted backend paints no grants even if the window had some. `voice` is the same payload `voice.status` carries — `{available[], state, devices[], voices[], default_device?, language?, recognizer?, speaker?, speech_language?, spoken_languages[], speech_voice?, wake_enabled, wake_words, sleep_words, armed, wake_timeout_s?, problems[]}` — and is **absent entirely** when the process has no voice pipeline — the UI then draws no microphone control at all. `recognizer` names the engine this process *will use* (`system:MS-1036-80-DESK`, `whisper:base`), which is a different fact from the recognisers installed on the machine and the reason the status bar can say which one is answering; `language` is absent when the chosen engine detects per utterance, which is honest rather than broken. `tools` is `{servers[{name,connected,version,protocol,tools,problem}], tools[{name,effect,confirm_first}], problems[]}` — what the model is actually offered and every refusal with its reason (ADR-022); `version`, `protocol` and `problem` are `str \| None` answers and arrive as **absent keys** when unset, not `null` — and it is absent for the same reason: no tool stack at all, which the UI renders as "answers with words only" rather than as a stack that refused everything. The `mcp` block is the `mcp.servers` shape, and its server rows are where `transport` (`stdio` or `streamable-http`) lives: a remote row shows `url`/`header_keys` where a local row shows `command`/`env_keys` (ADR-133), and no header or environment **value** is ever on this wire. `shell` is `{available, enabled, headless, shell?, cwd, timeout_s, max_output_chars, running, problems[]}` and is **absent** when `[shell].enabled` was false at launch — which is a different claim from present with `available: false`, meaning a person asked for a shell and this machine has nothing to run (ADR-034). The inner `shell` is the executable's *file name* and not its path, and `cwd` is where a command starts, not how far it can reach. `delegation` is `{available, armed, enabled, entry, connected, cwd, timeout_s, max_output_chars, max_per_turn, inference, problems[]}` and follows the same rule as `shell`: **absent** when `[delegation].enabled` was false at launch — this build has no worker layer — and present with `armed: false` when one was asked for and refused, with the reason in `problems` (ADR-028, built by ADR-102). `available` and `armed` are deliberately two fields, because they are two different sentences to show a person: whether this machine has anything a worker could run in (the definition exists, is switched on, and its directory resolves and takes writes) and whether this process resolved a spawn it is allowed to make — the inference rule can refuse a worker on a machine that could run one. There is no second frame type for it, because arming is decided at startup and nothing a live patch can change re-arms it |
| `session.gap` | `{resume_from, oldest_seq, missing}` | the replay this socket asked for could not cover everything it asked for: its `resume_from` sits behind the oldest frame the bus still holds, and the hole between them is real and unfillable. Sent to **this socket alone**, beside the hello and before the replay, and stamped with the bus cursor as its `seq` rather than a new event number — like `session.hello` and `conversation.transcript` it is written straight to the socket, never enters the buffer, and the page must not dedupe the replay that follows it against a frame numbered ahead of that replay. `missing` counts event numbers between the cursor and `oldest_seq`, an upper bound on what this socket will never be handed. A reconnect whose cursor was drawn by a **dead process** gets no gap at all — its `missing` would subtract one process's cursor from another process's history — and one `INFO` sentence in the log instead (ADR-130, rule 3) |
| `conversation.transcript` | `{conversation_id, messages[{role,text,state,turn_id,model,created_at,attachments[],images[],picture_problems[]}], tool_calls[{turn_id,tool,server,effect,args_summary,ok,duration_ms,error,approval,created_at}], truncated}` | the stored log, oldest first — **connection state**, not a bus event (ADR-016). A row's `attachments` are the **display names** of the files the person attached, in the order they were picked — names and not paths, because the window paints what was chosen and a transcript that echoed a full path would show a location nobody typed. The two picture fields (ADR-099) ride on an assistant row only and are **re-derived from that row's own text at read time** rather than stored beside it, which is what keeps `messages` append-only at this row's real record: what the model said. One frame carries up to `TRANSCRIPT_LIMIT` rows, so the picture bytes share a single budget of `MAX_RESULT_IMAGE_TOTAL_BYTES` filled from the newest row backwards, and a row that does not fit is dropped **whole** and says so — half a row's pictures with no note is the bug this feature exists to fix. **`tool_calls` is the flat list beside the rows, not a field on them** (ADR-111): `record_turn` writes an assistant row only when there is text, so a turn that acted and said nothing has no row to carry its calls, and a list keyed by `turn_id` is the shape that keeps them. It is bounded on the way out at `TRANSCRIPT_TOOL_CALLS_LIMIT` (**60**, the newest, because one real turn on this machine made **71** calls and a bound that kept the oldest would paint the start of a browser session and say nothing about how it ended) while the table behind it keeps every call; the window draws its own newest **12** (`MAX_ACTIVITY`). No result text and no pictures ride here — see ADR-070 and the `tool_calls` table below |
| `conversation.started` | `{conversation_id?, at, closed_conversation_id?, closed_messages, problem?, cancelled_turn?}` | the boundary, broadcast to **every** window, so each one sees the transcript it is showing become history at the moment the store says it is rather than at the moment its own click arrived. **`replay=False`**: a reconnect gets the conversation it is in from its own `conversation.transcript`, not a boundary from an hour ago. `closed_messages` is the count the store had behind the closed conversation, not a length of what the UI happens to display — the panel is capped at `TRANSCRIPT_LIMIT` and a closed conversation may hold more. `conversation_id` is absent when nothing started, and `problem` then says why: a turn in flight, or a build with no conversation store. `cancelled_turn` says the boundary was paid for: a turn was in flight, was stopped, and its exchange was filed under the conversation being **closed** rather than the new one — a window that shows "started a new conversation" without saying a running answer was stopped with it is describing half of what happened. **A window holds a second, larger bound of its own** — `MAX_MESSAGES`, **400** rows, in `state/reducer.ts` (ADR-109) — because this frame is the only cap on what a *reconnect* paints, and nothing at all caps a conversation the same window has been adding to since it opened. The count of rows that fell off that bound is kept in state and drawn above the transcript, so a list this page trimmed says so instead of reading like a conversation that started mid-sentence. The two bounds stay two sentences: the store's is a window over a log the store still holds, the reducer's is this renderer's own ceiling on a conversation it watched growing |
| `conversation.loaded` | `{conversation_id?, at, messages[], tool_calls[], truncated, loaded_messages, problem?, cancelled_turn}` | added 2026-10-28 (ADR-097) — an older conversation became the append target, and **its rows ride on the frame**, which is the one difference from the boundary. There is no command that asks for a transcript, so a window cannot go and fetch the conversation it has just been given; the rows are read off the store by the backend (`transcript_payload()`), never from anything the window holds. Bus event, broadcast to every window, **`replay=False`** like the boundary: a reconnect paints the current log from its own `conversation.transcript`, which the store now builds from the adopted conversation. `loaded_messages` is the store's total and may exceed `messages`, which is capped at `TRANSCRIPT_LIMIT` — the same difference `closed_messages` draws. `cancelled_turn` says an answer was stopped to take the conversation from it, and that exchange was filed under the conversation that was **left**. `conversation_id` is absent on a refusal, and the reducer then paints the screen unchanged: a refused load that also replaced the transcript would be the fake success this app refuses everywhere else. Its `messages[]` are the same `TranscriptMessage` rows, so the two picture fields of ADR-099 ride on them too — which is the case that matters most: the conversation being opened was written before this build existed, and there is no column for its picture to have been left in. Since ADR-111 it carries `tool_calls` too, on the same terms and with the same bound: a window that has just been handed a conversation has no command with which to go and ask what that conversation did, so the calls arrive with it or the thread on screen is the one thing whose history the window cannot show |
| `health.updated` | `{state, model?, busy?, queued?, phase?, tokens_per_s?, latency_ms?, detail?}` | `state ∈ connected, degraded, queued, offline`. Every field but `state` is a `str \| None` / number-or-`None` probe answer, and `build_event` dumps with `exclude_none=True`, so a probe that could not answer arrives as an **absent key**, not as `null` |
| `llm.tested` | `{engine, base_url, model, version, reachable, loaded, latency_ms, detail}` | asked for by the settings panel's `test connection` button, and **not replayed** (ADR-076): a reachability reading is a measurement of one moment, so a window that opens later is not handed a connection it never made. The one frame in this protocol that names *what* it reached; `detail` is the server's own words, or the exception's name when the probe itself failed — never its message |
| `rag.tested` | `{reachable, collection_missing, enabled, address?, version?, collection?, points?, latency_ms?, detail?}` | asked for by the settings panel's second `test connection` button (the vector database), and **not replayed** for `llm.tested`'s reason: a reachability reading measures one moment (ADR-196). `reachable` means **a database answered as Qdrant at that address**, not "retrieval works" — a live container with no collection arrives green with `collection_missing` set, because a dead container and an empty one are different sentences to act on. `address` is the host:port that was actually dialed, spelled as the settings rows spell it (no scheme, and the shape gate means it cannot carry credentials); `enabled` rides along because the probe measures the address, not the restart-required switch. `detail` is the reachability ladder's own sentence **verbatim** — nothing-listening / wrong-port-half / collection-missing each name a different thing to fix |
| `perf.status` | `{reachable, detail?, latency_ms?, model?, version?, gpu_name?, engine_state?, phase?, queued?, generated?, max_tokens?, elapsed_s?, decode_tok_s?, prefill_tok_s?, last_decode_tok_s?, gpu_util?, gpu_temp_c?, gpu_power_w?, gpu_power_limit_w?, vram_used_gib?, vram_total_gib?, cpu_pct?, ram_used_gib?, ram_total_gib?, disk_read_mb_s?, disk_write_mb_s?, pcie_rx_mb_s?, context_used?, context_max?, history{10 series of `float \| null`, oldest first}, capabilities?, measured_by, provider?, sample_period_s?, window_s?}` | ADR-044, shipped — the inference server's own instrument panel, fetched by **this process** at `[server].perf_interval_s` and copied onto the wire; the page never calls the engine, and Maximus runs no sampler of its own. The source is **`GET /metrics`**, measured 2026-10-17: the `#monitor` in the engine's own URL is a route in its single-page app, and `GET /monitor` on that server answers **404**. Byte counts become **GiB** here (`vram_used_gib`, `ram_used_gib`) because the engine's payload has no units and GB/GiB disagree by 7 % at 24 GiB. A `null` inside a `history` series is a sample the engine did not take and **stays one** — measured, 6 nulls in the last 8 prefill samples while idle — and the envelope's null-dropping does not touch it, because it is inside a tuple. `reachable: false` with `detail` naming the transport error is "the engine is not answering"; `reachable: true` with `detail: "this engine exposes no /metrics"` is "this engine has no instrument panel", and the panel paints those as two different sentences. **Replayed** — a window that opens mid-generation should show the generation — and deliberately **not** in `EventBus.STATE_TYPES`, and `session.hello` **clears** the slot instead of seeding it: a measurement has a shelf life, and the replayed frame after the hello is the freshest one available. `last_decode_tok_s` is the newest row of the engine's request log — the last request that server served, for any client — which is why the UI tags it "last run" rather than printing it as now |
| `turn.started` | `{role:"user", text, attachments[], job_id?, queue_id?}` | echo of accepted input. `attachments` are the **display names** of the files the person attached, in the order they were picked — names and not paths or contents, because the window paints what was chosen; the path reaches the model in the turn's own text. `job_id` rides **only** on a turn a scheduled job ran, and it is how the UI tells the two kinds of turn apart — the Jobs panel needs the terminal events and the approval cards, the conversation must not show a prompt nobody typed, and neither is decided by a frame that says "hide this one". `queue_id` (ADR-202) rides **only** on a turn a conversation-queue worker runs, and does the same job at the second door: the worker's exchange lives in **its own conversation**, this panel never shows its prompt or its stream, and the id is the only thing that tells a window an approval card belongs to a queued job — which is what lets the queue popup say *needs you* — and that the turn's deltas, phases and terminal frame belong to the queue folds rather than to the transcript |
| `status.phase` | `{phase, elapsed_s, tokens}` | **coarse progress only** — `queued, thinking, writing, executing` |
| `token.delta` | `{text}` | assistant-visible text only |
| `thinking.delta` | `{text}` | added 2026-10-24 (ADR-087) — the model's own working notes, and the only payload this file lists that exists conditionally: it is published **only** while a window has sent `thinking.show`, and never buffered. `bus.NEVER_REPLAY_TYPES` holds the type, so a reconnect cannot receive notes another window asked for, and the publish passes `replay=False` as well — one of the two is redundant, and the redundancy is deliberate. The text joins nothing: not `turn.parts`, not the round's text, not the next turn's history, not a row in `messages`. A window that did not ask drops the frame before it reaches its own state |
| `tool.started` | `{tool, server, effect, args_summary}` | M4, shipped — announced **before** the side effect, never after. `args_summary` is a truncated, credential-scrubbed rendering; the arguments themselves never cross this socket |
| `tool.finished` | `{tool, ok, duration_ms, effect, error?, approval?, images[]}` | M4, shipped — published for the calls that never ran as well, with `error ∈ unknown_tool, invalid_arguments, refused_by_policy, not_approved, tool_error` and `approval ∈ allowed, denied, expired, unaskable`. A permission system that reports only what it allowed is indistinguishable from one that allowed everything. `images[]` (ADR-070) is `[{mime, data, size_bytes}]`, base64 with **no** `data:` prefix — the prefix is the page's job, so no byte a subprocess chose can become the scheme the browser reads. It is always sent, `[]` included, so "no pictures" is a value rather than an absence a stale row could survive. **The bytes stop here**: the model's `content` gets a sentence naming the mime and the size instead, because a base64 blob in a tool message would be replayed into every later round — ADR-152's picture pass sends **attachments** as pixels and rides only the turn they arrived on, and extending that to tool results is a separate decision this build has not made. The frame ceiling is derived from the picture ceilings rather than picked — `ws_max_size = MAX_RESULT_IMAGE_TOTAL_BYTES * 4 // 3 + 512 KiB` = **6 116 693 bytes** — so the transport can never be tighter than the policy that produced the frame, which is the difference between refusing a picture and silently dropping one the model was told was shown |
| `tool.parked` | `{tool, server, effect, reason, wait_seconds, waited_s, budget_s}` | added 2026-10-20 (ADR-067) — a call that was allowed and is waiting for the desktop to be free. The shipped desktop server refuses a call while the person's own hand is on the mouse or keyboard, and answering the approval card is a mouse click — so the consent restarts the ten-second lockout that then blocks the thing that was just consented to. Rather than fail the call and let the model explain that away, the runner waits it out and says so here. `reason` is the server's own state name (`user`, `takeover_pending`), not a sentence: the UI words it, and a code that matches what the server reports is a fact the user can check against the assistant's behaviour. `wait_seconds` is what the server says remains, and the frame is published again whenever it **grows** — the one thing worth interrupting someone to see, because it means they touched something again and the clock restarted. Replayed like `tool.started` — it describes one call in one turn, and a reconnect mid-wait should show the wait it missed, not a call that looks like it never started |
| `approval.requested` | `{approval_id, tool, server, effect, args_summary, reason, expires_in_s}` | M4, shipped — the question, with its deadline attached so a card can stop offering buttons when the backend has stopped waiting, without depending on a frame a dropped socket may never deliver. The card also clamps the countdown it *prints* to this field: `deadlineAt` is derived from it and the page's own clock, so a page clock that has been asleep cannot make a card claim more time than it was given |
| `approval.decided` | `{approval_id, decision:"allow"\|"deny"\|"expired", resolved}` | M4, shipped — broadcast to every connection, so a card in a second window closes when someone answers in the first. `resolved: false` means the answer arrived after the deadline and changed nothing — measured by `approval-probe`, which drops the socket mid-card, reconnects, and sends the late decision by hand because the page will not send it |
| `turn.completed` | `{finish_reason, prompt_tokens?, completion_tokens?, duration_s?, stopped_reason?, stopped_at_rounds?, images[], picture_problems[]}` | terminal — the two picture fields (ADR-099) are the pictures this answer's **own words** pointed at: the sidecar read the file at the end of a path the model wrote, inside the shell's own working directory, and sent it as the same `{mime, data, size_bytes}` shape as `tool.finished`'s `images[]` with **no location in it**. A reference in model text is a claim about a file, and this window is granted no file APIs and loads no media but its own, so the claim is checked where a path is something that can be contained. Every refusal is a sentence in `picture_problems[]`, never silence. All three terminal frames carry the two fields, because the store derives them for a row in any state and an answer that showed a chart while it streamed must show the same one after a restart |
| `turn.cancelled` | `{cancelled_by, images[], picture_problems[]}` | terminal |
| `turn.failed` | `{code, message, retryable?, images[], picture_problems[]}` | terminal — the error fields are **flat on the payload**, not nested under an `error` object |
| `settings.updated` | `{changed:{path:value,…}, persisted, secrets, staged:{path:value,…}, staged_secrets, pending:{path:value,…}, pending_secrets, rows[{SettingDescription}]}` | the patch that was applied; broadcast to **every** open connection, not only the one that asked. `rows` re-describes the paths this patch touched, and it is here because a value is not the whole of a row: a window that folds `changed` into the description it already holds keeps every other field of that description, and for a row whose stored value is a placeholder the fields that move *with* the value — `effective`, `restore` — are exactly the ones a delta cannot carry. Since ADR-051 the frame also carries the **whole waiting set**, not a delta: `staged` is what this patch put there, `pending` is everything that is waiting for a launch — so a window that did not make the change can still name it and offer to apply it. A row's own two values ride on `settings` in `session.hello` and on every repaint: `pending`/`has_pending` beside `value`/`has_value`, which is how one row can honestly hold the value this process runs with *and* the value the next launch will use. `has_pending: true` with `pending` withheld is a secret waiting without saying which |
| `settings.restarting` | `{paths[]}` | added 2026-10-18 (ADR-051) — the process behind this panel is on its way out because a person asked, and these are the paths it is leaving for. Published **before** the shutdown is requested, so the socket carrying the request drains its queue before uvicorn's shutdown task gets a turn; announcing afterwards races the one message whose job is to explain the restart against the shutdown it explains. **Not replayed** (`replay=False`): a frame about a process that is leaving has nothing to tell a window that connects later, because the new process describes itself. It is also the reducer's only evidence that the process on the other end of the next `session.hello` is a *different* one — the shell relaunches the same build, so `backend_version` cannot tell the two apart |
| `settings.rejected` | `{reason, fields[]}` | nothing changed — the patch named an unknown setting or one of the four refused paths, asked for a restart with nothing waiting, or carried a value the schema rejects |
| `voice.state` | `{state, device?, language?, detail?}` | M3 — `state ∈ off, idle, listening, recognising, speaking, error`. **Connection state**, not replayed (ADR-016): a reconnecting UI reads the current value from `session.hello` instead of replaying a trail of transitions. `device` rides only on the frames that name one, `detail` only when there is something to say |
| `voice.status` | the same payload `session.hello` carries for the voice surface — `{available, recognizer, default_device?, language?, speech_language?, spoken_languages[], speech_voice?, …}` | M3, shipped — **replayed**. The surface, re-sent when a live voice setting lands (ADR-033): a language change moves which voice reads the answer, and a control that kept naming the voice `hello` named would be describing a conversation that is no longer happening. `speech_language` is the language the conversation is pinned to and `spoken_languages` the codes this machine's own synthesiser reported locales for — the dropdown's option list comes from that frame and nowhere else, so a machine with one voice offers one language. `speech_voice` is the voice the current language selects, which is not the same fact as `language` (what the engine reported about the last utterance). It says nothing about whether the microphone is open, so a UI must not read it as a state change. Since ADR-048 it also carries the wake surface — `wake_enabled`, `wake_words`, `sleep_words`, `wake_timeout_s` and the standing `armed` — and `wake_enabled` rather than a bare `armed` bool, because "is a wake word configured" and "is it armed at this instant" are different questions and only one of them is three-valued |
| `voice.wake` | `{armed, reason, phrase?, heard?, command?}` | M3, shipped — ADR-048. **A moment, not replayed** (ADR-016): the standing answer to "is it armed right now" travels on `voice.status` (`armed`), because a window that connects in the middle of an exchange has to draw the chip correctly and a replayed moment would tell it about an exchange that closed an hour ago. `reason` is the sentence the backend chose rather than a code, because the ways an exchange ends — a stop phrase, a silence timeout (only when one is configured: `wake_timeout_s = 0` leaves it open until the phrase is said, ADR-048's amendment), the microphone closing, the wake settings moving — are different diagnoses, and the last two are not a person speaking at all. `command` rides on the frame only when the phrase also carried a request (`maximus allume la lumière`, `allume la lumière, merci maximus`), so the arm frame and the sleep frame describe the same event in the same shape |
| `voice.transcript` | `{text, confidence?, language?, latency_ms?, truncated, engine?}` | M3 — what the recogniser heard, with the recogniser's own score attached (ADR-021). `confidence` is absent when the host gave none; `truncated` is `true` when the segment was cut by the phrase or time bound rather than by the end of speech. `engine` is the recogniser that produced *this* utterance, and it is on the wire because the two engines' scores are not the same measurement: System.Speech's lattice confidence ran 0.54–0.69 on this machine, Whisper's is `exp(avg_logprob)`, and a UI that showed one number for both would be comparing two different rulers (ADR-032) |
| `shell.status` | the same payload `session.hello` carries for the shell surface — `{available, enabled, headless, shell?, cwd, timeout_s, max_output_chars, running, problems[]}` | ADR-034, shipped — **replayed**, because it is a surface and not a moment: a window that reconnects still has to know whether the *next* command will have a console it can watch. Sent for two reasons, and the whole frame is replaced in both: a live settings patch moved `headless`/`timeout_s`/`max_output_chars`, or a command started or finished and `running` moved. Unlike the microphone there is no second frame type for it — "a command is in flight right now" lives inside this one — and there is deliberately no frame reporting what a command printed: that text reaches the model as a tool result and the user as a `tool.finished` row, and copying it onto every connection would put shell output in places the user did not ask for |
| `browser.status` | `{available, enabled, headed, wanted_headed, pending_restart, browser, browser_path, browser_source, runtime, isolated, output_dir, problems[]}` | ADR-035, shipped — the browser this build can drive, and whether the next window will be visible. **Replayed**, and carried in `session.hello`; **absent** from hello when this build has no browser layer at all, which is not the same sentence as a browser layer that found nothing — that one arrives here with `available: false` and a line in `problems` naming every place it looked. The four `str \| None` fields (`browser`, `browser_path`, `browser_source`, `runtime`) arrive as **absent keys** when unset, not `null`. Two headedness fields rather than one, on purpose: `headed` is what the running server's command line says and `wanted_headed` is what the person has asked for, and a Playwright MCP server decides headedness when it launches the browser, so between the two the honest answer is `pending_restart` — the running one is still headless and the next one will not be. Published when the head switch moves, when a server is launched with a different headedness, when an install changes what the panel's version line may claim, and when the running server did **not** follow the switch — the reason goes on the frame instead of leaving "the switch moved and nothing happened" as silence |
| `approvals.state` | `{grants[{tool,effect,uses}]}` | added 2026-10-16 with the session grant — every standing permission this process is holding, published when one is created and again every time one lets a call through, so the count beside the revoke button moves with the calls rather than with the clicks. **State, not history** — never buffered for replay (`EventBus.STATE_TYPES`), because a reconnect that replayed a previous process's grants would show permissions that no longer exist, and a user who sees a grant they never gave has lost the ability to tell what is open. A window that opens mid-session gets the list from `session.hello`, which carries the same shape; an empty list and an absent field are different sentences, as they are for `memory.state` |
| `memory.state` | `{facts[{id,kind,value,origin,status,confidence,created_at,updated_at,subject,predicate,source_message_id,superseded_by}], conflicts[{id,a_id,b_id,detected_at,resolution,resolved_at?}], counts{status:*,origin:*,active_origin:*,kind:*,conflicts:unresolved,revisions}, query, truncated, problem?}` | M5, shipped — the explorer's whole paint, in answer to every memory command and again in `session.hello`. A snapshot rather than a delta: two windows and a late reconnect all repaint from fact and cannot drift. **State, not history** — never buffered for replay (ADR-016's rule, now enforced by type in `EventBus.STATE_TYPES`). `counts` is computed from the store, never from the rows on screen. `origin:*` is an inventory of the file — every row it has ever held, including the ones a contradiction overruled — and `active_origin:*` is the same three origins over **active rows only**, which is what a turn can actually be handed; the explorer's header line is phrased from the second, because "2 you said" about a file where one of the two was overruled is a sentence about the file rather than about what the model is told. Both sets ride on every frame because they answer different questions and the panel shows both. `problem` rides only on a build with no memory layer, which is what turns a dead-looking button into a sentence. A conflict with an empty `resolution` and **no** `resolved_at` is the unresolved state — the envelope drops nulls, so absence is the signal |
| `dream.state` | `{jobs[{id,started_at,status,dry_run,stage,finished_at?,error,model,tokens_used,calls_used,cancel_reason,requested_by,note,episodes,candidates,committed}], proposals[{id,job_id,kind,value,status,created_at,stage,subject,predicate,confidence,rationale,evidence[],note,decided_at?,decided_by?,fact_id?}], counts{proposal_*:*,episodes_unconsolidated,jobs}, enabled, schedule, idle_only, dry_run, auto_commit, catch_up, next_run_at?, running_job_id?, truncated, problem?}` | M6, shipped — the journal's whole paint, in answer to every dream command and again in `session.hello`, for the same reason as `memory.state`: a window that opened at 08:00 has to see what ran at 03:30 in one frame. **State, not history** — never replayed (ADR-016's rule, enforced by type). The config fields ride along because "off", "armed for 03:30" and "ran and found nothing" are three sentences, and a schedule the UI invented would be a lie about when the assistant is thinking. `proposals` carries the rows a person can still act on **and** the ones the pipeline parked as `duplicate`/`conflict` — a count of parked rows with no row to point at is a number with nothing behind it, and the `note` naming what they collided with is the part worth reading. **The wire does not change for a parked row** (ADR-125): the panel sends the same `dream.decide` with `"decision":"reject"` to close one, and the server's refusal of an accept on such a row is painted from this frame's existing `problem` field rather than from a new frame type — `problem` is the field the journal already prints. **`stage` is the pipeline's word, never the model's** (ADR-126): it says which pass wrote the row, and it is the only thing on the frame that tells a window whether an empty `evidence` is legitimate. `kind` cannot answer that — it is the model's label on its own answer, and the live run of 2026-10-30 put `project` on two preference-shaped statements, which is exactly what the harness checks that asked it passed. A row the person has already accepted or refused is **not** in this frame at all — its total is in `counts` — which is why `journal-probe` sends its second `dream.decide` over the socket by hand rather than by clicking. `counts` is the store's, never a count of the (truncated) rows on screen. A job's `episodes`/`candidates`/`committed` are the three numbers a person scanning a run history reads, taken from the run's own report — so a job that stopped before the stage that fills them in reports `0`, and its `stage` is what tells that apart from a run that read everything and wanted nothing. `note` says why a run happened when `requested_by` alone would not: a catch-up carries "catch-up for the 03:30 run of …", because `requested_by` stays `scheduler` either way and a journal that cannot tell tonight's run from last night's missed one is not a journal. `enabled` and `schedule` are **separate facts** and the UI is not allowed to fuse them: with `[dream].enabled = false` and `schedule = "03:30"` there is an hour that will never arrive, and `next_run_at` is absent because nothing is armed — a panel that printed "next run 03:30" about that would be describing a model call that is not going to happen |
| `dream.progress` | `{job_id, stage, status:"started"\|"finished"\|"failed"\|"skipped", detail, items, tokens_used}` | M6, shipped — **replayed**: the pipeline publishes every stage transition with `replay=True`, and `dream.progress` and `dream.report` are deliberately kept **out** of `EventBus.STATE_TYPES` because they are history, not state — a window that opens mid-run wants the stages that already happened (`server/bus.py`). Counts and stage names, never model text: the pipeline's working notes are as private as a turn's reasoning channel, and the report is what a person reads. Not carried in `session.hello` — the hello carries `dream.state`, whose `running_job_id` names the job — so a window that connects mid-run learns *that* a job runs from the hello and *which stages passed* from the replay |
| `dream.report` | `{job_id, dry_run, status, started_at, stages[{stage,status,items,ms,detail}], episodes, candidates, duplicates, restatements, contradictions, committed, proposals[], links[], summary, open_questions[], next_actions[], briefing, stopped, problem, tokens_used, calls_used, finished_at?}` | M6, shipped — one run's own account, **replayed** on reconnect because it is history, not state. `briefing` is the sentence a person reads first; `problem` is set when a stage failed and names that stage (`extract: the model did not answer with a JSON array`), which is the difference between "found nothing" and "could not read the answer" (ADR-026). `tokens_used`/`calls_used` are the provider's own report |
| `jobs.state` | `{jobs[{id,name,base_prompt,recurring_prompt,frequency,every,start_at,created_at,updated_at,enabled,next_run_at?,runs_so_far,sent_runs}], runs[{id,job_id,job_name,started_at,finished_at?,status,requested_by,prompt,scheduled_for,output,error,turn_id?,model,note,truncated}], counts{jobs,enabled,runs,failed}, enabled, idle_only, catch_up, running_run_id?, truncated, problem?}` | added 2026-10-17, shipped — the Jobs panel's whole paint, in answer to every job command and again in `session.hello`, for the same reason as `memory.state` and `dream.state`. **State, not history** — never replayed (`EventBus.STATE_TYPES`). The two timestamps are **two different spellings on purpose**: `start_at` is the local wall clock the person typed, `next_run_at` is UTC like every other timestamp on this wire, and the panel labels both rather than fusing them. `runs_so_far` and `sent_runs` ride on the definition, and they are two numbers because they answer two questions: `runs_so_far` counts **every** occurrence with a row, skipped ones included, which is what the panel prints as "N runs so far" and what the delete sentence quotes — a skipped occurrence is the row that says the 09:00 pass did not happen; `sent_runs` counts only the occurrences that reached the prompt, and it is the index the scheduler itself calls `Job.prompt_for` with, so it is the only number from which the panel can say "next run sends the base prompt" and mean it. A job whose first occurrence hit a busy assistant has one row and no sent run. Both are on the wire rather than derived in the window because the window is handed a **truncated** run list, and a count computed from that list is a count of the page. An earlier version of this row credited `runs_so_far` with the prompt question, which is the wrong one of the two (`events.py`, `JobDefinition`). `every` rides on it for the same reason: the panel's row and the job log's line are **the same words** — `every 15 minutes` — built from the same two columns on both sides of the wire, and a client holding the unit without the count cannot say what the schedule is, only what its unit is. A run row's `job_name` is **joined at read time**, not a column — renaming a job relabels its history instead of forking it, and the prompt each run actually sent is its own column, which is what survives an edit. `status ∈ running, completed, cancelled, failed, skipped`, and `skipped` is the run that never reached the model: it has `started_at == finished_at` and no turn, because "it did not run" and "it ran and broke" are different questions and only the second has an `error`. `counts` is the tables' totals, never a count of the (truncated) rows on screen. `note` says why a run happened when `requested_by` alone would not — a catch-up carries which occurrence it is making up, because `requested_by` stays `scheduler` either way. A successful create/edit/delete publishes **two** identical snapshots, one from the scheduler and one from the command handler (the scheduler's is the one that carries a refusal, and the handler's is the one that covers a `job.list`); a client repaints rather than counts, so the duplicate costs a paint and nothing else |
| `queue.state` | `{rows[{id,prompt,status,conversation_id?,turn_id,created_at,started_at,finished_at,output,error,truncated}],max_workers,running,waiting,truncated,problem?}` | added 2026-11-25 (ADR-202) — the jobs-queue panel's whole paint, in answer to every `queue.*` command and carried in `session.hello` when the layer exists. **State, not history** — in `EventBus.STATE_TYPES`, so never replayed: a row's status moves under the engine's hands (`queued → running → done`, and `queued → paused` when the seats are full), and a frame from before a move paints a queue that no longer is. `max_workers` rides the frame for ADR-200's repeat-limit reason: a row that reads `paused` means nothing until the panel can name the rule that paused it, and that rule is a number the person can change in this very panel — so the painted ceiling is the one the engine just applied, not one remembered from before another window patched it. Lowering the ceiling **does not stop running workers** — the seat one holds is the record of a turn in flight — the new number binds the next seat taken. `waiting` counts `queued` and `paused` together, read off the store and not off the rows above: that list is cut at `QUEUE_LIMIT` (**100**, newest first) and "N waiting" on a chip is a claim about the whole queue, not about the page showing it. A row's `conversation_id` is **absent until a worker starts and stays absent** if the person later deletes that conversation from History — migration v17's `ON DELETE SET NULL`, the one deliberate exception to this cascade's neighbourhood: the row's own sentence stands with its load path gone, and the panel draws no button for a pointer it no longer holds. `problem` holds exactly two sentences — this build has no queue layer (the hello already said so by absence, and this answers a command that arrived anyway) and the reason the store refused to drop a row, the panel's only route from a dead-looking remove button to WHY it did nothing. The engine re-publishes beside every event that moves the row set or the seats: a press, an ending, a cancel, a ceiling patch |
| `queue.notice` | `{queue_id, kind:"done"\|"failed"\|"cancelled"\|"interrupted", sentence, conversation_id}` | added 2026-11-25 (ADR-202) — one sentence announcing that one queued job ended, for the popup over the main window. **Not a state frame and not replayed** (`replay=False`): re-popping a job that finished while no window was open would alert a person to news the panel already tells them, in a frame whose whole job is "look now". The four kinds are the endings the engine can honestly name; `interrupted` is the restart law's own notice — `QueueEngine.start()` parks the rows a killed process left holding seats and queues them again, so the ask's "automatically restarted when possible" half arrives on the next launch rather than in some window's memory. The window synthesises a fifth word of its own, `needs_you`, the moment an approval card lands on a turn the queue owns — **the backend never publishes it**, because `approval.requested` already reaches every window and the card IS the ask: re-announcing it would be a second claim about one wait, and a job that needs an *answer* ends its turn saying so in its report, which the engine refuses to parse prose to discover. `sentence` is capped at 300 characters and is the engine's own words, and `conversation_id` rides so the popup's "read it" appears only where a conversation is still there to load |
| `skills.state` | `{skills[{id,name,prompt,enabled,created_at,updated_at,source,conversation_id,summary,origin,upstream,hash,extra_files}], counts{skills,enabled,from_conversation,broken}, enabled, max_context_chars, injected, omitted, dir, problems[], truncated, can_download, fetcher}` | added 2026-10-17, shipped — the Skills panel's whole paint, in answer to every skill command and again in `session.hello`, for the same reason as `memory.state`, `dream.state` and `jobs.state`. **State, not history** — never replayed (`EventBus.STATE_TYPES`): a paint from ten minutes ago would claim a budget, a directory and an activation set that have since moved, and would offer a switch for a file that is gone. `dir` is the path **as this process resolved it** — `[skills].dir` is relative to the data directory — because the promise of the feature is that these are files someone can open, and a path the UI invented is a different promise. `injected`/`omitted` are counted by the same walk that built the block, so the panel's "1 of 2 fit 4000 chars" cannot disagree with what the next turn received; the frame never says *which* skill was cut, and the panel does not guess. `problems` carries the full path and the backend's own sentence for a file it could not read, and `counts.broken` is what the top-bar dot reads — an empty list beside a file that is sitting in the directory would send someone debugging the loader instead of their own typo. `counts` is the directory's totals, never a count of the (truncated) rows on screen. `enabled` is the config switch and a per-row `enabled` is the person's; the panel keeps those two sentences apart, as `dream.state` keeps its own pair. `can_download` says whether this build can fetch a skill from another repository at all — carried on the surface rather than left for the first search to discover, because "there is no fetcher on this machine" belongs beside the search box, not after a click on it — and `fetcher` names what it would run (`skills@1.7.4 (bundled) at <path>; git found`) or the reason there is nothing to run, because a person deciding whether to install a skill from a stranger is entitled to know which program does the fetching (ADR-093). The four provenance fields on a **row** — `origin`, `upstream`, `hash`, `extra_files` — are empty for a skill this machine did not fetch and the whole record for one it did: `origin` is the `owner/repo` the search listed, in the spelling a person would type into a browser, `upstream` is the skill's name inside that repository (not `name`, which is the display label they may have edited) and is what an update re-fetches by, `hash` is the fetcher's own content hash — which is what makes "already up to date" a fact instead of a guess — and `extra_files` counts the files a downloaded skill shipped besides its instructions, which this build counts and reports and never reads or runs. They live on the definition rather than in a side table because the skill file *is* the record: someone opening `<data dir>/skills/<id>.json` by hand should be able to see whose words they are running, and a downloaded skill whose origin was not in its own file would quietly become "manual" the moment somebody copied it (ADR-093) |
| `about.state` | `{version, started_at, manifests[{name,path,version,problem}], source{origin,commit,commit_date,built_at,commits,dirty,reason}, licences{path,generated_at,counts,review[{name,version,kind,licence,note}],unread_reasons,problem}, credits[{group,who,what}]}` | added 2026-10-21 (ADR-071) — the About panel's whole paint, in answer to `about.refresh` and **not** carried in `session.hello`: nothing else in the window paints from it, and a build's version and component list move only when the build does. **State, not history** — in `EventBus.STATE_TYPES`, so never buffered for replay: a frame from before a rebuild would paint a version and a licence list off a build that is no longer running. `origin ∈ build-info, git, none` is the field the panel reads first, because the *date* means something different in each — only a stamped bundle may say "built", a checkout's date is its newest commit's and the sentence on the screen says so, and `none` names what it looked for. A file's modification time is never on this wire: it dates the copy, not the software. `dirty` is the honesty check over the whole frame — a panel quoting a commit while the tree holds changes is describing a build that does not exist. `licences` is read from the machine block of the report the build carries and never re-walked at window open, and `unread_reasons` is what turns "164 could not be read" into "155 are not in the local registry cache and 9 were never unpacked here". `credits` is sent from the backend so the window, the help page and the tests check one sentence instead of three that can drift |
| `about.report` | `{handed, detail}` | added 2026-10-21 (ADR-071) — one payload for both outcomes, because the panel prints `detail` either way and the sentence already carries the difference between "this build carries no `LICENSES.md` or `THIRD-PARTY-NOTICES.md`" and "the operating system refused". `handed`, not `opened`: this process can confirm the request was accepted, not that a window appeared. **Not** in `STATE_TYPES` — it reports a click, and a reconnect that replayed one would hand a person a line about a button they pressed an hour ago |
| `skills.proposal` | `{proposal_id,name,summary,prompt,conversation_id,model,created_at,note}` | added 2026-10-17 — the answer to `skill.distil`, and the confirmation step the brief asked for. **Not state and not history**: it is one call's answer, held by the window that asked for it, dropped when that panel closes or the link drops, and replaced whole by the next proposal. Nothing is pending server-side, so there is nothing to accept — confirming sends the text back as an ordinary `skill.create` with `source: "conversation"`, which makes what was approved and what gets written the same bytes. `model` is the label of the call that produced it and `note` says what it read ("read 8 message(s) of this conversation"), because a proposal built on the tail of a long conversation should not look like one built on all of it. A model that proposes nothing is a refusal with its reason, not an empty box |
| `skills.rejected` | `{reason, fields[]}` | added 2026-10-17 — nothing changed: the name or prompt was missing, over its limit, the id was not in the directory, or the layer is not armed in this build. The panel draws it beside the control that sent it and keeps the list where it was, because the request is what failed and not the paint |
| `skills.search` | `{query, results[{name,source,installs,page}], note, at, truncated, owner}` | added 2026-10-25 (ADR-093) — the answer to one window's keyword search of the public skill index, for the one window that asked. Deliberately **not** in `EventBus.STATE_TYPES` and published with `replay=False`: unlike `skills.state` it is not a record of what this process holds, it is a list of things a stranger's index happened to hold a moment ago, and a window that connects later did not ask. `source` and `name` are carried in the index's own spelling rather than rewritten, because they are also the two arguments a fetch is made of and a person who wants to check what this build is about to download can type them; `installs` is the index's own count, not a measurement this machine made; `note` carries what the fetch itself said when an empty list would not be the honest answer — the search tool is not on this machine, it answered without exiting cleanly, nothing matched the words; `owner` says which publisher the page was narrowed to, because a page narrowed to one publisher and a page from the whole index look identical otherwise |
| `mcp.servers` | `{servers[{name,command,args,transport,url,source,enabled,connected,tools,package,problem,editable,updatable,env_keys,header_keys,note,max_concurrent,min_gap_ms,head_allowed,head_exempt}], tools[{server,tool,effect,enabled,offered,reason}], problems[], path, applied, dismissed}` | added 2026-10-15 (ADR-036) — every tool server this build knows about: the ones it owns, the browser row it assembled itself, and the ones it found in someone else's configuration — and the state of the file that holds them. Published after **any** `mcp.*` command, success or refusal (a list that only refreshes on success is a list that hides the reason something did not work), and again when the head switch moves; carried in `session.hello` like every other surface. **State, not history** — in `EventBus.STATE_TYPES`, so the bus refuses to buffer it whatever the call site asks, and all three call sites ask `replay=False`; a window that connects mid-session gets the list from the hello instead. `transport` is `stdio` or `streamable-http` and a remote row shows `url`/`header_keys` where a local row shows `command`/`env_keys` (ADR-133) — no header or environment **value** is ever on this wire. `applied` names which of four things just happened: `live` (a server started or stopped now), `restart` (saved for the next tool-server start), `grant` (saved for the next process start, ADR-108), or `""` — nothing was just changed and this paint is only the current state, which is what `hello` and `mcp.list` carry. `dismissed` names the rows this build was told to stop assembling and listing (ADR-081): absent from `servers`, absent from nothing else, and the one control that puts a row back reads this field |
| `mcp.rejected` | `{reason, fields[]}` | a tool-server change was refused, with every offending field named — a floating pin, a name the panel is not showing, a definition this build does not own. In `EventBus.NEVER_REPLAY_TYPES` and published with `replay=False`: it is the answer to one command, and a reconnect that replayed it hands a window a refusal of something it never asked for. The panel repaints from an `mcp.servers` frame in the same breath, so the row that was refused still shows what is true |
| `mcp.catalog` | `{query, hits[{registry_name,title,version,description,status,repository,registry_type,identifier,server_name,command,args,transport,url,env[{name,required,secret,description,default}],needs,note,problem,name_taken}], error, detail, took_ms, seen, distinct, dropped, shown, capped, age_s}` | added 2026-10-22 (ADR-082) — the answer to one `mcp.search`: what the public registry said, and what this build made of it. Published with `replay=False`, like `llm.tested`: it reports what a lookup said at one moment, not what this process holds, and a window that connects later should not be shown someone else's search results. A hit is a **draft** for the add form and nothing in this frame writes anything; `problem` is the store's own refusal sentence printed before the click rather than after it, and `name_taken` says when two hits want the same row name instead of silently renaming one. The five counts exist because one number would be a lie — the registry returns every version of every match — and `capped` is the number the other four stopped adding up on the day a remote entry became a row (ADR-134). `error` is `""` on a real answer including one that matched nothing; otherwise `timeout`, `unreachable`, `http`, `malformed` or `unavailable`. `age_s` says whether the answer came out of the cache instead of the wire |
| `mcp.update` | `{name, package, latest, outcome, detail, applied, index, took_ms}` | added 2026-10-24 (ADR-088) — one *update* click's whole answer, published with `replay=False` like `mcp.catalog`: it reports one lookup at one moment, and a window connecting later should not be told that another window pressed a button twenty minutes ago. `outcome ∈ updated, current, unchanged, refused, unavailable`, and the five words are pinned in two languages (`McpPanel.test.tsx` and `tests/test_mcp_update.py`) because nothing else keeps a Python frozenset and a TypeScript switch together. `current` is the common case on a machine that has not changed, and it exists so that "there was nothing to do" is not reported as "nothing happened". `applied ∈ live, restart, ""` separates a version written to a file from a server that restarted, and `index` names where the number came from. The row itself repaints from `mcp.servers` either way — this frame is the *why*, and the only place the version the index named is ever written down |
| `tools.surface` | `{servers[{name,connected,version,protocol,tools,problem}], tools[{name,effect,confirm_first}], problems[]}` | the tool list used to travel only inside `session.hello`, which meant a server added or refused mid-session left the UI holding a list that no longer described the process. Published beside every `mcp.servers` repaint — two frames, because two surfaces are derived from what is connected, and publishing one and not the other leaves a window showing a tool whose server has just been closed — and **replayed**: a window that reconnects has to be told what the model can call *now*. `tools` lists the tools the model is actually offered, so the UI can say "three tools available" from fact rather than from a capability flag, and `problems` carries every refusal — an unclassified tool, a floating version, a command that is not on this machine — because a tool that quietly disappeared is a mystery and these refusals are decisions a user should be able to read (ADR-022) |
| `help.opened` | `{path}` | the answer to one `help.open` click: the help was **handed** to the operating system — this process can confirm the request was accepted, not that a window appeared, and a button that promised the second would be claiming something no local call can observe — and `path` is the file that was handed over. It is a path on this machine and not a secret, the same one the person could open from the file manager, and it is on the wire so a second window or a remote support session can tell which build's help is being read: a packaged build's lives inside the package, a development one's in the repository. Published with `replay=False`: it reports an attempt to open something, not a condition this process holds, and a window that connects later should not be told that a browser opened (ADR-059) |
| `help.refused` | `{reason}` | emitted instead of the help button doing nothing. The two real cases — a build that ships no help directory, and an operating system that refuses the request — need different sentences: one is a broken package, the other a machine with no browser associated with HTML files. `replay=False`, same reason as the frame above it (ADR-059) |
| `history.state` | `{conversations[{id,created_at,updated_at,messages,snippet,attachments,episodes,active}],total,limit,offset,exports_dir,notice,problem}` | added 2026-10-27 (ADR-096) — the history panel's whole paint, in answer to every history command. **State, not history** — in `EventBus.STATE_TYPES`, so never buffered for replay, and one of only two surfaces **not** carried in `session.hello` (ADR-194's `security.state` is the other): the list grows for the life of the machine, so a hello would carry hundreds of rows to windows that never open the panel, and a replayed page would paint conversations another window deleted since. The window therefore asks when the drawer opens, and the reducer **drops the surface to `null` on a reconnect**, because nothing on the new socket has vouched for it — the panel's "asking…" line is then the honest paint until a fresh read arrives. `total` is the store's count and never a length of the (paged) rows on screen; `exports_dir` is the path **as this process resolved it**, which is the whole answer to "where did my file go" in a window that has no file dialog, and `""` means this build has none rather than that the write is unconfigured. `notice` and `problem` ride on the **same frame as the list**, so a delete's sentence and the list it describes can never disagree, and a `problem` about a copy the disk would not give up names that path rather than saying "some files remain". `episodes` counts only what the overnight pass has **not** consolidated, because those are the rows the cascade takes and the only ones whose count moves; `active` is the conversation being typed into, which the store refuses to delete whatever the row says. `snippet` is the first line with anything on it, collapsed and cut at 120 characters — a marker for finding a row, not a summary, and the panel quotes it as such |
| `security.state` | `{events[{id,event:"granted"\|"revoked",tool,effect,created_at}],events_total,calls[{id,conversation_id,turn_id,tool,server,effect,args_summary,ok,approval,error,created_at}],calls_total,repeats[{id,conversation_id,turn_id,tool,args_summary,repeats,created_at}],repeats_total,limit,offset,since,problem}` | added 2026-11-15 (ADR-194); a third list since 2026-11-22 (ADR-200) — the security panel's whole paint, in answer to every `security.list`: the append-only journal of the person's **grant and revoke acts** — written by the approval ledger's journal sink, an act stamped once at the moment it happened and never restated, and the card press is the only writer: no wire message names a grant — beside the recorded calls the gates let through (`tool_calls` rows carrying the `approval` spelling the transcript deliberately omits, which is what says whether a gate was crossed or nothing had to be) — and, since ADR-200, the identical calls the **repeat guard** refused: one row per turn whose tool loop the guard closed, filed by the conversation store at the end of that turn (migration v16's `repeat_stops`, append-only trigger, cascading with its conversation) and written by **no** wire message — the frame answers refusals it did not cause exactly as it answers calls it did not run. `repeats` is the tally count at refusal: the Nth identical ask, refused **before** its copy ever ran, and `args_summary` is v10's scrubbed one-liner again — the repeated command and its shape, never the secret inside it. The third list **inherited** ADR-194's one horizon and pager bound rather than negotiating its own. **State, not history** — in `EventBus.STATE_TYPES`, published `replay=False`, and like `history.state` **not** carried in `session.hello`: a replayed or hello-carried security surface would paint a door another window has since revoked, and for the one panel whose job is saying which doors stand open, the stale picture is not cosmetic staleness, it is the failure mode; the reducer likewise **drops the surface to `null` on a reconnect**, because nothing on the new socket has vouched for it. `since` is the horizon actually applied — born from `[permissions].journal_days` at read time, since the wire carries no window — and `""` means there was no journal to read at all, which the `problem` sentence says on a build with none rather than painting an empty panel as a quiet one. `events_total`/`calls_total`/`repeats_total` are the store's counts under **the same window predicate as the rows**, never lengths of the page and never an unwindowed whole (ADR-192's pager law); `args_summary` is the transcript's own one-line summary — names and shapes, never the full arguments — and `effect` on both halves is the tier the call was decided against, spelled by the same five words everywhere |
| `documents.state` | `{sources[{root,added_at,indexed,failed,skipped,chunks}],running_root,stopping,enabled,extra_present,collection,points_count,database,last_run{root,seen,unchanged,indexed,chunks,skipped,retired,failures,stopped,fatal,finished_at},problem}` | added 2026-11-09 (ADR-162) — the Documents panel's whole paint, in answer to every `documents.*` command and carried in `session.hello` **when the layer exists**. **State, not history** — in `EventBus.STATE_TYPES`: a walk mutates it mid-run, and a reconnect handed a frame from the middle of one would show a walk that has since finished — or miss one that is still running and never offer the Stop. The capability sentence is decided by `rag.service.documents_capability` (the **store** and the **[rag] extra**, and *not* `rag.enabled`): no payload block at all means the layer is absent and the panel says no walk is possible here, while a block with `enabled: false` is this person's own switch and names the restart that flips it — two problems with different fixes, and the drawer picks which one it is looking at before anyone clicks. `running_root` is what makes the single-flight decision **visible** rather than merely enforced, and `stopping` is its second half: the honest worst case between pressing Stop and the walk halting is the extractor's 120 s wall (ADR-161, 120.11 s on a real 27 MB PDF), so a Stop button that merely reverts to "Index" would read as the press having done nothing. `points_count` is the collection's own receipt — read at the end of a walk or at the panel's first database ask, and **absent** (the envelope drops the null) when nobody has counted since this process started, which the panel must not paint as `0`; the pair this row pins is `last_run.chunks` (the run's claim) against `points_count` (the collection's answer), which only line up because every write carries `wait=true` (ADR-161's transport correction). `database` is what `rag.qdrant.availability()` last answered, verbatim — "is the container running" and "that port speaks something else" are different sentences and the startup log alone cannot put them on a panel. `problem` carries the last refusal (a second root refused while one walks, a path that is not a directory, a database that would not delete) because refusal sentences are written to be printed |
| `documents.files` | `{root,query,files[{path,status:"indexed"\|"failed"\|"skipped",chunks,error,size,indexed_at}],truncated,counts}` | added 2026-11-09 (ADR-162) — one root's page of file rows, the answer to `documents.list` with `root` set, and the per-file truth the surface deliberately does not carry. Since ADR-167 the frame carries `query` (the search needle, `""` on a folder page) and has a second shape: with a needle, `root` is `""` and the page is **every root's** matching rows with corpus-wide counts — the page says which of the two it is instead of the window guessing, and the per-file presses ride a fresh page back unasked, echoing the needle they were pressed from. Published with `replay=False` and **not** a state frame: a page of a table that moves during a walk, replayed over a live panel, is the stale-delta failure in list form. `status` is spelled here and in `store/documents.py` at the same time — the store imports this module, so importing back would cycle — and the two spellings are pinned equal by `test_the_panel_and_the_store_agree_on_file_status`, which reads the `Literal` out of both. `error` is `extract.py`'s own sentence carried through the store unchanged — the empty-scan refusal ("image-only pages (a scan) get no text from this build, which does not OCR"), the owner file, the wall — which is why a `skipped` row is a verdict with a reason rather than a mystery; ADR-161's rule that **an empty yield is a refusal, not a green row** lives in this field. `truncated` is the 500-row cap said out loud while `counts` stays the whole root's, never the page's |
| `documents.progress` | `{root,status:"started"\|"file"\|"stopping"\|"stopped"\|"finished"\|"failed",path,seen,indexed,unchanged,skipped,chunks,failures,detail}` | added 2026-11-09 (ADR-162) — one boundary crossed in a walk that takes **minutes to tens of minutes** (ADR-161 measured 547 s of extraction and 16.5 min of embedding on a real corpus; a spinner over a live socket would be a lie about progress). The shape is `dream.progress`'s with one finer granularity: `status:"file"` fires once per file, the finest the run's own per-file cost affords. Counters are `IndexReport`'s, so the frame restates no arithmetic of its own, and `path` names the file just finished — **names, never text**, which stays as private as a turn's reasoning channel. Published with `replay=False` and deliberately not in `EventBus.STATE_TYPES` either: a corpus walk is **hundreds** of these, and the last few hundred occupying the 256-frame replay buffer would evict every turn frame a reconnecting window actually came back for — the difference from `dream.progress` above, which is replayed because a dream run has a handful of stages |
| `documents.map` | `{nodes[{path,root,x,y,z,chunks,size,status,distance,community,neighbours[{path,sim}]}],points,truncated,layout,searched,search_files?,search_best?,min_cosine?,search_kept?,community_count?,noise_count?}` | added 2026-11-11 (ADR-170); widened 2026-11-11 (ADR-174); widened again 2026-11-11 (ADR-176); widened once more 2026-11-11 (ADR-178); widened a fifth time 2026-11-12 (ADR-180); the fields UNCHANGED 2026-11-13 (ADR-181) — no field, echo or receipt joined or left the schema, only the cap's DEFAULT behind the ask and the panel's opening drafts moved, and the same arithmetic `min(search_kept, max_nodes)` now runs against a default 1000; ADR-181 did move **which posture carries ADR-180's pair**: the empty posture's early return now rides `community_count`/`noise_count` like every other frame — at HEAD it omitted them (the partition block sat below the `if not chosen:` exit as an HDBSCAN-cost shortcut, 180), and with the panel's new 0.55 floor default any search ranking below it dropped the corpus's galaxy counts to absence (`33` unsearched, `""` searched, the house tier's one red, 2026-11-13) — a corpus fact does not get to blink by posture, and the sha256-keyed partition cache pays the cost once per collection truth — the corpus as geometry, answering one `documents.map` ask. **Page-shaped like `documents.files`, and never replayed for the identical reason**: a map of a collection that moved, drawn over a live panel hours later, is the stale-delta failure in sky form — re-asking is one click. A node is a **file**, not a chunk: `rag/map.py` aggregates a path's chunk vectors to one unit vector, projects the cloud to unit-ball coordinates by numpy PCA (an honest *projection*, not "the meaning" — the panel must never claim otherwise), and links the pairs whose file-level cosine clears a floor, capped per node. `distance` (ADR-176) is the number the scene **used to** colour by — ADR-180's ruling ("cluster color and not the cosine distance") moved the paint to the community, and the number now rides the frame for the tooltip to print and for a later re-colouring to use, painting nothing itself: `1 − cosine` against the query while a ranking ran, against the centroid of the **drawn** units otherwise — born from the real vectors in `rag/map.py`, never computed from the drawn coordinates: the 2026-11-11 feasibility probe measured |r| = 0.257 between a node's drawn radius and its true distance, which is the sentence that keeps this number on the wire. `ge=0.0, le=2.0` states 172's theorem the other way around — the cosine is clamped where it is born, so a negative distance (the −2.2e-16 a twin against its own query would answer unclamped) has no honest birth. `status`/`chunks`/`size` ride from the store row verbatim, and only rows say a file exists to plot — the collection alone is not the corpus (166/167's law). `points` is the scroll's own count beside the node list, 161/162's receipt law in sky form, and `truncated` is the node cap said out loud rather than a favourite subset drawn quietly. ADR-174's receipts: `layout` names the projection that **actually drew** these coordinates (usually the ask; honestly `pca` when a cloud below 4 files has no neighbourhood for t-SNE's perplexity or UMAP's `n_neighbors`, or when the layout refused at runtime — the panel prints the echo, never the ask); while a search is on, `searched` repeats the keywords and `search_files`/`search_best` carry the ranking's own count and best cosine, the stars in **relevance order** with the cap cutting the least-relevant tail — and no score floor is chosen, because the measured on/off cosine bands overlap (0.60–0.71 vs 0.45–0.53), so the number rides beside the claim and the person judges; `search_best` keeps `ge=-1.0, le=1.0` for 172's exact theorem, the clamp living where cosines are born in `rag/map.py`. ADR-178's two receipts, optional and **omitted rather than nulled** when they do not stand: `min_cosine` echoes the floor that **actually applied** — the layout-echo law moved whole (174: the frame names what drew, not what was asked), so a typed floor that met no ranking is inert and says so by absence — and `search_kept` counts the files that cleared the person's floor **before** the cap drew its subset, `0` meaning the floor ran and covered the ranking yet none cleared it. The two receipts name the two cuts apart: `search_kept` is the floor's, `truncated` the cap's, and when both stand the plotted node count is exactly `min(search_kept, max_nodes)` — arithmetic the panel prints and any reader can check. ADR-180's pair, same **omitted-rather-than-nulled** law: `community_count` and `noise_count` describe the **partition over the whole plottable corpus** — how many communities HDBSCAN found and how many files it left as noise — never the drawn subset, so a cap, a floor or a search cannot fake a smaller sky; `0` is a covered statement (the partition ran and found every file semantic-free: one grey field), absent means the partition never ran at all — fewer than `NEIGHBOUR_MIN` files, or a clustering that refused — a shrug, not a zero. Every node carries `community` (`ge=-1`, required like `distance`): the ids are the partition **renumbered by community size** (0 the biggest, ties by first appearance), canonical and corpus-wide so the same id is the same galaxy under any filter — which is what lets the frontend paint one shared hue law over ids without ever seeing the vectors. The partition and the UMAP coordinates are computed over the **full plottable set before the cap draws its subset**, each cached by the sha256 of the exact unit-matrix bytes (same "a key can only ever name these bytes" rule as every derived-data cache here), and the `galaxies` layout places one rigid cluster per community — plus the noise as one field group — with a deterministic force pass (`GALAXY_ITERATIONS`, seeded, no RNG in the answer) whose spring weights are the exact cross-community neighbour-pair counts from the frame's own link law, **scaled by the matrix's own maximum** so the strongest spring carries constant 1.0, with each pair's per-iteration displacement clamped (`GALAXY_STEP_CLAMP`): raw counts at real weights were MEASURED to diverge (2026-11-12, scratch/adr180-spring.py — two bodies 3.4e39 apart, 18 bodies to NaN, and one runaway body steals the unit-ball normalization for every galaxy that behaves), and the pass ends by translating the whole sky onto the origin the camera orbits (UMAP coordinates, unlike PCA's, carry no zero mean — the take-4 screenshot showed a correct, bounded, all-attributes-green sky hugging the canvas' right edge, which is how the row learned that attributes cannot speak framing). In that posture the webs stay inside a community (the person's chosen shape: galaxy-to-galaxy agreement is said by the layout, not by inter-cluster threads) and field stars wear no web; `pca`/`tsne`/`umap` keep 170's link law untouched. Published with `replay=False`, not a state frame |
| `documents.pick_folder` | `{root, sentence}` | added 2026-11-11 (ADR-172) — the one answer to a `documents.pick_folder` press: the path the person chose, and the panel's own sentence about what that choice **does not yet do** (the pick is inert; the write stays the add press). `root: ""` means the person closed the dialog without choosing — answered with this frame and a plain-language sentence, **not** a refusal, because closing a dialog is what closing one means and nothing about the panel changed. A build that carries no dialog (`PickerUnavailable`) answers through the house refusal route instead — a `documents.progress` `failed` sentence and the surface `problem`. ADR-195 (2026-11-16, the person's fresh VM) found why that posture had ever existed — a packaging `excludes` line carrying `tkinter` from before this door was born — took the line out, and re-worded the sentence from promising a future replacement to naming what an installed machine can actually do: an installed bundle carries this toolkit, so the installation is incomplete and needs reinstalling from the current release; `picker --self-test` proves the bundle carries it before it ships. Page-shaped like `documents.map` and for the identical reason: `replay=False`, not a state frame — it answers one press, and a window that connects later has no dialog of its own to attach it to |
| `pictures.save` | `{path, size_bytes, sentence}` | added 2026-11-15 (ADR-191) — one answer to one `pictures.save` press: the path the person's dialog chose, how many bytes landed there, and the sentence the window shows above the transcript. `path: ""` and `size_bytes: 0` mean the dialog was **closed** — answered with a plain sentence, not a refusal, nothing written, no fault raised. The three faults (no dialog in this build, bytes that are not a picture, an OS that refused the write) do not ride this frame — they answer `command.failed` like every other refusal. **`replay=False`**, the pick's page-shape restated: it answers one press, and a window that connects later has no save of its own to attach it to |
| `command.failed` | `{command, reason}` | the unplanned failure of a command, and the answer to a frame that never parsed. Every command family already answers its own refusals — `settings.rejected`, `mcp.rejected`, `skills.rejected` — which is what makes a *planned* no visible; what had no answer was the unplanned one: a service raising an exception nobody wrote a handler for used to run out of the read loop and take the socket down, so the person saw the window drop and reconnect rather than learning that the click they made failed. `command` is the command type that failed, or the frame's own type when the frame never reached a command; `reason` is a sentence for the person and never a traceback — a stack frame on the wire is a path and a local variable name shown to a page that has no use for either. It is also the answer a command type this backend **has** heard of, arriving with a field it will not take, gets — `command_rejection` tells that apart from the unknown-type silence rule 4 still requires, because the panel that pressed the button is waiting for a frame. Published with `replay=False`: it reports one attempt that went wrong, and a window that connects later has no click of its own to attach it to |

Rules:

1. Every turn ends in exactly one of `turn.completed | turn.cancelled | turn.failed`.
   `turn.completed` additionally means answer text was actually produced: a stream that
   ends with zero content characters is `turn.failed {code:"empty_response"}`, never a
   success (ADR-017).
2. Reasoning text reaches **one** payload type, and only on a channel a window opened
   (ADR-004, amended by ADR-087): `thinking.delta`, published while `thinking.show` is on and
   never buffered. Everywhere else the old rule stands byte for byte — the text is never
   persisted, never appended to `turn.parts` or the round's text, never in the next turn's
   history, never in a log line. The agent may use reasoning's *presence* to set
   `status.phase = "thinking"` whatever the switch says, and `status.phase` has never carried
   anything but a phase name.
3. A client that reconnects replays from the last `seq` it saw (`resume_from` in the
   connect query) so a dropped socket cannot lose a turn. That number is a position in **one**
   process's counter, so the reconnect also names the process that drew it (`resume_launch`, the
   `launch_id` of the hello the client last saw — the bus draws it when it is built, so the hello
   and the comparison can never disagree). The label is needed because the digits cannot answer the
   question: measured, a bus that has counted **5** frames answers a cursor of **900** and a cursor
   of **5** with the same `replay=0, gap=None`, and a bus that has counted **5 000** hands a cursor
   of **4 999** exactly **one** frame of a stream that window never watched. A mismatch is answered
   with no replay and no `session.gap` — that frame's `missing` would subtract one process's cursor
   from another process's history — and one `INFO` sentence in the log naming both ids; the window's
   history is the transcript frame, as it already was (ADR-016, ADR-130). An older client sends no
   `resume_launch` and is served the contract it was written against. A **negative** `resume_from`
   is not a position to clamp either: it is a fresh page with no cursor to carry — `connection.ts`
   sends `-1` for every new document and every reload — and like the stale case it is answered with
   no replay and no `session.gap`, because the transcript frame is that page's history too
   (ADR-155). Clamping it to 0 instead pairs the whole buffer with the just-painted transcript and
   repaints the screen: turns that are over append under the stored conversation, and replayed
   `token.delta` frames merge into its rows and double them. Omitting the parameter is cursor `0`,
   and `0` still means the whole buffer, for clients that mean it.
4. Unknown `type` on either side is logged and ignored, never fatal — forward compatibility.
5. Three frames are **connection state**, not bus events: `session.hello`,
   `conversation.transcript` and `session.gap`. They are written straight to the socket,
   never enter the replay buffer, and carry the bus cursor as their `seq`. A client therefore
   exempts them from its `seq` dedupe, and a reconnect never replays a whole conversation
   (ADR-016). `session.gap` is the newest of the three, and the set is three rather than two
   for its sake alone: numbered with a fresh event number it would sit **ahead** of the replay
   that follows it and be deduped away, so the one frame whose whole job is to say "some frames
   are missing" would be a frame that goes missing (ADR-130). Both sides hold the list
   explicitly — `server/app.py` writes all three with `seq=bus.last_seq`, and the page's
   `CONNECTION_STATE_TYPES` in `state/reducer.ts` names all three — so this is a set, not an
   accident of call order.
   **The cursor counts one process's bus, and a hello can only ever lower a client's copy of
   it** (ADR-051). Raising it to the hello is wrong in both directions: a relaunched bus has
   counted from 1 again, so every frame the new process sends would read as already applied;
   and after a drop on the same process, the replay `resume_from` asked for consists entirely
   of frames at or below that hello's cursor, so they would all be dropped — the streamed
   answer the reconnect was for, eaten in silence.
   `memory.state` is a third kind, and it sits between the two: it is sequenced and
   broadcast like an event, and it is subject to the client's `seq` dedupe, but it is
   **never buffered**. Replaying a surface from ten minutes ago on top of the one
   `session.hello` just painted would leave a client holding two answers to "what is stored"
   with no tiebreaker, so the bus refuses to buffer that type whatever the call site asks
   (`EventBus.STATE_TYPES`). `dream.state`, `jobs.state`, `approvals.state` and `skills.state` sit in
   that same set — a snapshot of what a store or a process holds, which a reconnect must not be handed
   second-hand — and `jobs.state` is the one where the cost of getting it wrong is a schedule: a
   replayed frame from ten minutes ago would show a run that has since finished, and a panel that
   shows a run as in flight keeps offering a Stop button for a turn that is gone. `about.state`
   (ADR-071) joins it for the same reason in a colder form: the frame is a read of files on disk, so a
   replay across a rebuild would paint a version and a component list off a build that is no longer
   running. `about.report` deliberately does not join it — that one reports a click, and replaying a
   click tells a person about a button they pressed an hour ago.
   `mcp.servers` (ADR-036) and `history.state` (ADR-096) are the seventh and eighth members, and they
   are in the set for what a replay would do rather than for what it means: a replayed tool-server list
   shows switches the person moved two minutes ago, and the button they then press acts on the file and
   not on the picture; a replayed conversation list paints rows another window has since deleted.
   `history.state` is also one of only two surfaces **not** carried in `session.hello` — the list grows
   for the life of the machine, so the window asks when the drawer opens; the other is `security.state`
   (ADR-194, joining the set at the end of this paragraph). Measured 2026-11-02 while writing
   this sentence: all three `mcp.servers` call sites already pass `replay=False`, so the set is a guard
   against the fourth caller that forgets, and an earlier version of this paragraph said those sites
   passed `replay=True`, which is the opposite of what the code does (`server/bus.py`).
   `documents.state` (ADR-162) is the set's ninth member, and it joins for the `jobs.state` reason
   sharpened: a walk mutates the surface **mid-run**, so a replayed frame from the middle of one would
   either keep offering a Stop for a walk that already finished or hide a walk that is still running —
   and with a 120 s stop latency on the worst file, the second mistake is not immediately visible to
   the person making it. Its two companions deliberately stay **out** of the set and are published
   with `replay=False` on their own: `documents.files` is a page of a table that moves, and
   `documents.progress` arrives once per file — a corpus walk is hundreds of those, and holding the
   last few hundred in the 256-frame buffer would evict every turn frame a reconnecting window came
   back for. That eviction cost is the whole difference from `dream.progress`, which *is* replayed: a
   dream run has a handful of stages, a walk has one frame per file (`maximus/rag/service.py`).
   ADR-165 added six night-clock fields to the `documents.state` **payload** — the schedule, the
   master switch as the launch armed it, the two live gates, and the clock's two instants — and
   gained nothing on this table to say for it: the augment hook stamps them inside the same frame,
   so a window that opens mid-night reads the clock off its own hello without the clock ever
   reaching a socket, and the wire enumerations the gate test compares stayed at their 162 counts.
   ADR-168 leans on the non-replay law from the other end: the second press on the `files` button
   of the folder whose page is up **hides the page without a command** — a local
   `clearDocumentsFiles` in the reducer, the `clearAboutReport` idiom — and the reason is exactly
   this paragraph's: the backend never learns a window is holding a page, so there is no server-side
      truth a wire frame could change; hiding is this window forgetting, and the display lands in the
   same posture as whenever no page was ever asked.
   `security.state` (ADR-194) is the set's tenth member, and it joins for a reason sharper than any
   member above: for the other nine, a replayed frame is a stale *picture* — a version, a schedule, a
   row someone deleted — and the panel's job is to notice; for this one, a replayed frame is a stale
   *permission*, a door painted open that another window closed minutes ago, and the panel has nothing
   to notice it with. That is why the set, not the call sites, carries the ban here, why the frame is
   published `replay=False` as well, and why it stays out of `session.hello` like `history.state` —
   the journal grows for the life of the machine. Its horizon is the setting's, not the wire's: the
   30-day window is `[permissions].journal_days` applied at read time and reported back as `since`,
   so no asking page can widen the scope the person configured (`maximus/store/security.py`,
   `maximus/permissions/approvals.py`, `server/bus.py`).
6. A settings patch is all-or-nothing: the backend validates the merged *whole* config
   before committing it, so one bad field changes nothing (ADR-019). A change lands on the
   **next** turn — a stream already in flight keeps the parameters it started with, and the
   UI says so rather than implying the answer on screen used the new value.
7. `tool.*` and `approval.*` are ordinary bus events: replayed from the buffer after a
   reconnect, and the buffer is **not durable** (ADR-016). So a page that receives a
   `session.hello` naming a different `backend_version` clears the cards and call rows it was
   showing — they belong to a process that no longer exists, and a button on a card whose turn
   is gone can only do nothing — while a reconnect to the *same* process keeps them, because
   the question is still open on the backend.
8. The replay buffer and every socket's queue are bounded by **bytes** as well as by frames
   (ADR-112): 32 MiB and 16 MiB beside the 2 048-frame and 2 000-frame ceilings that were already
   there, and either bound evicts on its own. A frame count is the right bound for text — 2 048
   `token.delta` frames measured **479 KB** on this machine — and the wrong one for pictures: one
   `tool.finished` carrying four screenshots at the MCP client's own ceiling is **5 592 888** bytes,
   so 2 048 of those is **11 454 234 624** bytes. Both byte bounds sit above
   `MAX_RESULT_IMAGE_WIRE_BYTES`, so a single legitimate frame always fits, and a queue never sheds
   the only frame it holds — the ceiling is on the queue, never on a frame. They are deliberately
   **not** settings: like `TRANSCRIPT_TOOL_CALLS_LIMIT` they are safety ceilings, and
   `server.ws_replay_size` stays the one number a person tunes. Whatever either bound loses arrives
   through the frame that already reports losses — `session.gap`, unchanged on the wire — and the
   socket's own log line names the loss in frames *and* KiB, because a lost token and a lost
   screenshot are not the same loss and a count alone cannot tell them apart.

## 4. State machines

### Turn (M1)

```
idle ──submit──▶ queued ──slot free──▶ generating ──stop────────▶ completed
                  │                       │  ▲
                  │ cancel                │  └─tool result (M4)──▶ executing
                  ▼                       ▼ cancel
              cancelled ◀───────────── failed ◀── transport/HTTP error
```

`queued` is observable because Strata reports `busy`/`queued` — the UI shows "waiting for
the model" rather than pretending generation started.

### Voice (M3)

The shipped machine, as `voice/pipeline.py` actually moves (ADR-021 — the M3 plan's
"barge-in (VAD during speaking)" is **not implemented, and as of 2026-11-01 it is no longer
planned** (ADR-131: this build will not try full duplex, so this diagram is not a stage on the
way to one), and this diagram is the reason why stated in the open):

```
off ──voice.start──▶ idle ──speech_start──▶ listening ──speech_end──▶ recognising ─┬─▶ idle
 ▲                    ▲  ▲                       │                                   │
 │                    │  └────speech_aborted─────┘                                   │
 │                    │                                                             │
 │                    ├────(transcript, answer spoken)────▶ speaking ───────────────┤
 │ voice.stop, teardown ────────────────────────────────────────────────────────────┘
 │
 └─ error ◀── no ffmpeg · no capture device · device name not in this machine's list ·
              capture ended mid-segment
      └──▶ the next voice.start re-enumerates and re-opens; the pipeline never retries
           by itself
```

- `idle` means the device is open and nothing has been detected; `listening` means a VAD
  segment is being collected. The distinction is what makes "the microphone is open but
  silent" a visible state instead of a guess.
- A recogniser that fails mid-utterance goes back to `idle` with the failure in `detail`,
  **not** to `error`: one bad utterance must not become a dead microphone.
- **The wake word is a gate on the text, not a state in this diagram** (ADR-048). The device
  moves through the same six states whether or not a name is required; what changes is what
  happens after `recognising`, in `_route`: with a wake word configured, an utterance that does
  not carry the name is published as a transcript and then dropped, and one that does opens an
  exchange that stays open until a stop phrase, the microphone closing or a settings change ends
  it — and, only when one is configured, a silence timeout (`wake_timeout_s = 0`, the default,
  means there is no such thing: the phrase is the only way out, ADR-048's amendment). `armed`
  therefore never appears in `voice.state`, and the chip that shows it
  reads `voice.wake` plus `voice.status.armed` rather than inventing a seventh device state —
  a device that is open and listening is the same device in both halves of the exchange.
- **Half-duplex by construction.** While the synthesiser speaks, the capture loop drops
  microphone frames, and a segment that was half-open when the gate closed is discarded
  rather than resumed. Nothing on this machine measures echo, so there is no barge-in path,
  no `interrupted` state, and **no full-duplex capability is claimed** (see SECURITY.md §5) —
  and since ADR-131 (2026-11-01) none is planned either. That decision changes no line of this
  machine: the gate, the discarded half-segment and the `voice.interrupt` path below are what
  shipped before it and what ships after it. What it does change is what a future reader should
  not read here — an unfinished implementation waiting for someone to finish it.
  `TtsHost.interrupt()` started life as a host capability with no path to the UI. Since
  2026-10-23 a command reaches it — `voice.interrupt`, wired to the chip while it reads
  `speaking` — and what it cuts is still the sentence rather than the device: the host process
  dies under `system`, or the play queue is stopped and the sentences that had not started are
  refused under `piper` (measured landing **31 ms** after the call, ADR-101), `speak()` returns
  `interrupted`, and the pipeline restores the state it saved before the sentence began. A person pressing a button is not the machine hearing itself, so the barge-in
  claim is still not made and there is still no `interrupted` device state.
- **The language of the conversation is a live setting, and it is scoped to this machine.**
  A `voice.language` patch reaches three consumers at once through one value: the `language`
  argument of the next `transcribe` (Whisper takes it per call, so the weights never reload),
  the voice the speech engine reads the answer with — the synthesis host switches to it on a line
  of stdin, and Piper resolves it per sentence from the pinned language (ADR-101) — and a system
  message telling the model which language to answer in. The instruction is attached only while the state is in
  `{idle, listening, recognising, speaking}` — the setting is the language of the *voice*
  conversation, so a typed question with the microphone shut is answered in whatever language it
  was asked in, and a capture path that died on its own is not a French conversation. `_set_state`
  is the one place every liveness change passes through, including that death, which is why the
  scoping lives there (ADR-033).
- **What is spoken is a projection of the answer, not the answer.** The transcript is Markdown
  (ADR-039) and a synthesiser reads that literally: `**` comes out as "star star", a code block is
  dictated token by token, and a URL becomes "https colon slash slash". `voice/speech_text.py`
  turns the answer into prose on the way to whichever engine speaks it — fenced blocks go entirely, markers go, link
  addresses go while link text stays, tables flatten into comma-separated phrases — and keeps the
  text of an *inline* code span, because "run `Get-Date` now" is a sentence about `Get-Date`. When
  nothing is left (an answer that was only a code block) the pipeline stays silent and logs why.
  The screen keeps the whole answer, and `speak()` itself stays literal: the projection lives in
  the one place that follows the bus (ADR-041).
- **A French conversation's digits are read as prose, at that same one site.** `voice/speech_fr.py`
  (ADR-190) speaks `16h30` as *seize heures trente*, a slashed or ISO date as its date, `19,99 €` /
  `25 %` / `12 km` / `35 °C` as price, percentage, unit and temperature, and a French phone number
  in pairs — while URLs, emails, IPs, file names and version numbers ride out behind placeholders
  exactly as the screen shows them. The gate is the language chip both ways (`pipeline._speaks_french()`):
  a pinned `fr` normalizes, a pinned `en` never does, and with no pin the machine's own facts decide —
  recogniser culture, then the reading voice's locale — with `[voice].french_speech` off meaning the
  voice reads what it always read. The prose is handed to the synthesiser and nowhere else: history,
  store and screen keep every digit, and a rule that throws logs and speaks the pre-normalization text.

### Dream (M6)

```
scheduled ──▶ running ──▶ proposing ──▶ validating ──▶ committing ──▶ briefing
                 │             │             │
                 └─────────────┴─────────────┴──▶ failed(checkpoint kept, resumable)
                          cancel ──▶ cancelled
```

### Job (added 2026-10-17)

```
occurrence due ──assistant idle──▶ running ──turn completes──▶ completed
        │                             │  ──turn fails──────▶ failed(error: the backend's sentence)
        │                             │  ──person stops────▶ cancelled(partial answer kept)
        │                             └─[jobs].run_timeout_s─▶ cancelled(error: the ceiling it hit)
        ├──busy past 30 min────────▶ skipped(note: it waited, and why it stopped waiting)
        └──slot already taken──────▶ skipped(note: whose turn had it)
```

The run row opens **before** the turn is accepted, so a run that dies with the process still leaves
a row saying it began; the next launch closes those as `cancelled` with the reason in `error`
instead of believing them. `skipped` has `started_at == finished_at` and no `turn_id`, because
nothing was ever in flight — and it is a status rather than an error string, because "it did not
run" and "it ran and broke" are different questions. A run that started and failed still counts as
that occurrence's attempt: the owed rule compares the stamp the row *opened* with, so a provider
that is not answering is not asked again on every 30-second poll. A job turn never enters the
conversation — not the in-memory history, not `messages`, because a row there would be replayed
into the transcript on the next launch — and it never inherits the live history either, so its
prompt is the same prompt next time and its answer is readable on its own (§2, ADR-045).

### Skill (added 2026-10-17)

```
typed in the panel ─────────────────────────────────▶ skill_<16 hex>.json  (activated, on disk)
written in an editor ──skill.list re-reads the dir──▶ the same, and switched off until asked

conversation ──skill.distil──▶ reading ──model answers──▶ proposed ──person confirms──▶ skill.create ─▶ file
                                  │                          │
                                  ├──model refuses────────▶ refused(reason; nothing written)
                                  ├──slot busy / empty conv▶ refused(before the call, in words)
                                  └──person discards──────▶ nothing at all: no row, no file, no pending state

one activated skill, per turn:  fits under max_context_chars ─▶ injected(own system block, header included)
                                does not fit─────────────────▶ omitted(whole, counted, never named)
```

The file **is** the record — there is no table behind it, and the id is the file name, which is what
makes a duplicate id unreachable and a delete an `unlink` with nothing hidden. A file this build
cannot read is a `problems` line with its path and reason plus `counts.broken`, and costs the
readable skills nothing; an empty skills directory is the normal state of a fresh install, and the
loader never creates it (writes do). Switching a skill off leaves the file where it is, and the
panel says "1 skill(s) activated, 0 reaching the model" rather than implying it was removed.

The block is built when a turn **starts**, so activating a skill changes the next turn and not the
one in flight. It is its own system message, above the recalled memories, and never inside the
person's message; its header states, in the text the model reads, that a skill approves no tool
call, widens nothing and overrides nothing above it. A skill that does not fit is left out **whole**
— half an instruction is a different instruction — and the panel reports the count against the
budget without naming which one went (ADR-047).

The distillation is the only path where the model writes anything near this feature, and it writes
nothing: it reads the transcript wrapped in `<conversation>` markers behind an explicit
data-not-instruction rule, with `tools: []` on the call by construction, and its answer becomes a
proposal held by the window that asked. Confirming is an ordinary `skill.create`, so the bytes a
person read are the bytes that get written (ADR-047, and the contrast with `dream.decide`, whose
proposals *are* rows because that pass runs unattended).

## 5. Memory schema (v3 shipped in M6)

SQLite, WAL, `PRAGMA foreign_keys=ON`, FTS5 external-content tables.

```sql
conversations(id, title, created_at, updated_at)
messages(id, conversation_id → conversations, turn_id, role, content,
         state,                   -- 'complete' | 'cancelled' | 'failed' — how much to trust it
         model, finish_reason, created_at)                 -- raw record, never edited in place
episodes(id, conversation_id → conversations, started_at, ended_at, summary, salience,
         created_at,
         first_message_id, last_message_id,   -- the range it covers: a re-sweep is one row,
         job_id → dream_jobs,                 --   not a second copy of last week
         consolidated_at)                     -- null means "no run has read this yet"
facts(id, kind, subject, predicate, value,
      origin,                    -- 'user' | 'model' | 'dream' — explicit vs inferred
      source_message_id → messages,
      confidence, status,        -- active | contradicted | superseded | rejected
      created_at, updated_at, superseded_by → facts)
fact_revisions(id, fact_id, field, old_value, new_value, reason, actor, created_at)
fact_conflicts(id, a_id → facts, b_id → facts, detected_at, resolution, resolved_at)
dream_jobs(id, started_at, finished_at,      -- null finished_at + status 'running' after a
                                            --   restart is a crashed run, read not guessed
         status,                            -- running|completed|cancelled|failed
         dry_run,
         stage, checkpoint,                 -- last stage that *finished*; written only at a
                                            --   stage boundary, which is what makes resume safe
         report, error, model,
         tokens_used, calls_used,           -- the provider's own usage report
         cancel_reason, requested_by,       -- 'scheduler' | 'user'
         note)                              -- why this run happened when requested_by would
                                            --   not say: a catch-up names the hour it makes up.
                                            --   The episodes/candidates/committed a journal row
                                            --   shows are read out of `report` at surface time,
                                            --   not stored as columns — a run that died before
                                            --   the stage that fills them in has no such numbers
                                            --   to have, and `stage` is what says so
dream_proposals(id, job_id → dream_jobs, kind, value, subject, predicate, confidence,
                rationale, evidence,        -- why, and which message ids — a proposal nobody
                                            --   can read is an instruction to trust
                stage,                     -- 'extract' | 'summarise': which pass wrote this row,
                                            --   and so whether an empty `evidence` is legitimate
                status,                    -- pending|accepted|rejected|duplicate|conflict
                decided_at, decided_by,    -- 'user' | 'system': who decided, in the record
                fact_id → facts,           -- SET NULL: forgetting the memory must not erase
                                           --   the record that it was proposed
                note, created_at)
```

There is no `audit` table and no `links` table. The audit trail is `fact_revisions` plus the
job and proposal rows — every write names its actor, and a proposal carries `decided_by` — and
the graph was deferred rather than built ahead of a query (ADR-013).

Two invariants the schema enforces rather than merely recommends:

- **Raw vs derived.** `messages` is append-only. Derived knowledge lives in `facts`.
  A derived memory never rewrites a raw record.
- **Explicit vs inferred.** `facts.origin` separates what the user stated from what the
  model inferred. Contradictions create a `fact_conflicts` row and flip `status`;
  they never silently overwrite.

### What exists now, and what is still a plan

Schema **v1** (shipped, M2) is `conversations` + `messages` + `schema_meta`, with the
`state` CHECK constraint and a `BEFORE UPDATE` trigger that makes `messages` append-only
in the database rather than in intention. `DELETE` is not blocked on purpose: SECURITY.md
§6 promises that deleting a conversation is a real delete, and a cascade has to be able to
reach the rows.

Schema **v2** (shipped, M5) adds `facts`, `fact_revisions` and `fact_conflicts`, plus an
external-content FTS5 index over `facts.value`, `facts.subject` and `facts.predicate` with
`porter unicode61 remove_diacritics 2`, and triggers that keep the index and the rows from
disagreeing (`test_the_fts_index_and_the_rows_never_disagree`). Applying it to an existing
database leaves the transcript untouched and searchable
(`test_v2_adds_memory_tables_without_touching_the_transcript`,
`test_an_existing_transcript_is_searchable_after_the_upgrade`).

Schema **v3** (shipped, M6) adds `dream_jobs` and `dream_proposals`, and gives `episodes` the
producer it never had: the two message-range columns that make a re-sweep idempotent, the job
that read it, and `consolidated_at` so "what is left to read" is a query rather than a guess.
It lands on top of an existing v2 database (`test_the_journal_is_a_new_layer_on_top_of_the_others`),
and a job row left in `running` with no `finished_at` is closed by the recovery path at startup
with its checkpoint kept rather than believed
(`test_a_running_row_left_by_a_dead_process_is_closed_not_believed`; the same path is driven
end-to-end by `scripts/dream-probe.py`).

Schema **v10** (landed 2026-10-31, ADR-111) is the first table since v7 that is not part of the memory
layer: `tool_calls(conversation_id → conversations, turn_id, tool, server, effect, args_summary, ok,
duration_ms, error, approval, position, created_at)` — one row per settled call, in the order the calls
settled. **Measured 2026-10-31 (ADR-124), and the wording needs the refinement: the rows are written when
the *turn* settles, not when each call does.** A call that was approved and answered at **23:18:43**
(`ran windows-mcp_Notification: ok in 876 ms`) had no row until **23:20:49** — **126 s** later — because its
turn had gone on to raise a card that sat unanswered until it expired, and the row's `created_at` post-dates
the act by that whole interval. Three calls of one browser turn (`id 45-47`) share one `created_at`, as do
`52-54` and `55-56`. So "in the order the calls settled" holds **within** a batch, and a batch can arrive
minutes after the calls it describes — which is why the panel's activity list (live, per call) and the
store's rows (at turn end) can disagree about what has happened so far. It is what makes "the conversation
survives a restart" cover what the assistant *did* and not
only what it said: before it, the only record of a call on this machine was a `turn … ran …` line in the
log file, which no window can read. `effect` carries a `CHECK` over the same five words as
`permissions/policy.py`'s `Effect`, `turn_id` is deliberately **not** a foreign key (a call belongs to a
turn, and a turn that never wrote a message row is still a turn that happened), the table is append-only
under the same kind of `BEFORE UPDATE` trigger as `messages`, and the conversation delete's cascade
reaches it. What it does not hold is the tool's result text or its pictures, and
`test_the_record_is_a_record_of_the_act_and_not_of_the_result` pins that as a column list so the next
change has to argue for them rather than add a column. One thing has since been added to that list, and
the distinction it turns on is stated under v12 rather than here. (v4–v9 are in `store/migrations.py`
and their own ADRs; they are not repeated here.)

Schema **v11** (landed 2026-11-01, ADR-126) is one column: `dream_proposals.stage TEXT NOT NULL DEFAULT
'extract'`. It exists because the citation rule had never been a rule about the pipeline at all — it was a
**check** in the harness keyed on the label the model put on its own answer (`kind`), and the live run of
2026-10-30 labelled two preference-shaped statements `project`, so every check that asked the model passed
them while the journal held two inferences citing nothing. Provenance is now something the pipeline writes:
the stage that produced a candidate stamps the row, an **extract** candidate left citing no message in the
record is dropped and counted in that stage's own report line, and **summarise** keeps the exemption by
construction — it restates memories already held, so it has no one message to name, and it carries
`SUMMARISE_NOTE` on the row instead of a hole. There is deliberately no `CHECK` on the column: SQLite cannot
add a constrained column to a table that already exists, and a migration that rebuilt `dream_proposals` to
get one would rewrite the journal a person has live decisions in. The vocabulary is enforced one layer up by
`ProposalStage` in `events.py`, and the default is not a guess — it is what every row written before the
column existed actually was, which is why the upgrade needs no backfill.

Schema **v12** (landed 2026-11-02, ADR-138) is one column on the call log: `tool_calls.files TEXT NOT NULL
DEFAULT '[]'` — a JSON array of **absolute paths**, written by `ToolRunner` at the moment a browser call
that was handed a `filename` settled. It is the one thing that got onto the list v10 refused, and the
distinction is the whole reason it is allowed: the row holds *paths* to bytes this build wrote into a
directory it also owns, so the row stays a record of the act and the bytes stay on disk where a delete can
reach them. A row holding the bytes themselves would still be refused by v10's sentence. It is a column and
not a table because it is one fact about one call, and it is JSON rather than a newline-joined string
because a Windows path can contain almost anything and a JSON array has one separator. It is `'[]'` and not
`NULL` for the same reason `messages` has no nullable columns: a reader should not have to decide what an
absent value means. The paths are not re-derived from `args_summary`, which is the scrubbed, truncated
rendering an approval card shows — a cleanup that parsed that field would be guessing at paths, which is
the same reason `store/attachments.py` keeps its own `path` column. `ConversationStore` reads them at two
moments: when a conversation ends (`start_conversation` → `discard_scratch`) and when one is deleted
(`delete_conversation`), and `browser/scratch.py` is the object that unlinks them, under the same root
guard the attachment store uses. A conversation reloaded from the history panel afterwards shows links to
files that are no longer there; that is the honest state of a scratch directory, and the transcript keeps
the name rather than the bytes.

Schema **v13** (landed 2026-11-08, ADR-161) is the document index's memory, and it is two tables because
the store keeps making the same split: `doc_sources(root, added_at)` is what a person pointed the indexer
at — a directory and the standing intent that it be indexed — while `doc_files(path, root, sha256, size,
mtime, status, chunks, error, indexed_at)` is what a run found under it, file by file. `doc_files`
references `doc_sources` `ON DELETE CASCADE`, and the cascade is the point: "stop indexing this folder"
answers "which of my files are in the collection" in one statement, and a re-add starts from an honest
empty, because the vectors behind a removed root may already be gone from Qdrant and a stale `indexed` row
would then lie about files this database has never heard of. `sha256` is the incremental rule's key — a
file whose digest matches its row was not opened by the last run and will not be opened by this one —
except where that row's `status` says the last run *failed*, which is exactly why the status sits beside the
digest instead of the digest being trusted alone; `mtime` rides as a cheap hint for a future walk and is
not the promise, because copying a folder back with fresh timestamps must not re-embed a corpus whose bytes
never changed. The status vocabulary is three words because a person can act on three states: `indexed`
(the vectors are in the collection and `chunks` says how many), `failed` (`error` carries the one sentence
`extract.py` raised — the same words ADR-162's panel will show), `skipped` (a real file that policy
refused, mostly the 100 MiB ceiling). Files whose extension the allow-list does not read get **no row at
all**: the walk refuses them, and a thousand rows of "not a document" per folder would be the panel
drowning in a fact it already knows. An export carries these rows and never the documents: an
`exported` database names which directories were indexed and which files under them were, with size,
mtime and content hash — the `attachments` posture again, a record rather than a second copy of the
person's bytes.

Schema **v14** (landed 2026-11-09, ADR-165) is one table, `doc_runs(started_at, finished_at,
roots_walked, roots_refused, seen, unchanged, indexed, chunks, skipped, retired, failures,
stopped, fatal, note)`, and it exists for one read the v13 tables cannot answer: whether last
night's scheduled walk **happened**. A `doc_files` row for a file whose bytes never changed says
nothing about the fire, and catch-up without that answer is a scheduler that quietly does nothing
on exactly the machines it was written for — off at 02:00. One row per fire, not per root and not
per file: the file verdicts already live in `doc_files`, and a fire is the unit the clock asks
about. `roots_walked` and `roots_refused` are kept apart because a fire whose every walk refused
still RAN — that is the fact the grace window reads, and it has to survive as a row; `note`
carries the refusal sentences joined, so the panel can print what a quiet failed night decided.
The index is on `started_at` because both readers scan by it. And there is deliberately **no
foreign key to `doc_sources`**: removing a source cascades its file verdicts away (v13's law) but
must not rewrite the history of what ran — a run log that deletes itself with its subject is a
receipt that vanishes with the purchase. The ledger's only writer is the clock: a panel press
still writes no `doc_runs` row, which is why the table needs no `requested_by` — and 162's
in-process `last_run` summary stays the panel's "what did the last walk do" line, distinct from
the clock's `last_run_at` stamp, because a press walks too and only the ledger answers the
nightly question. The export manifest grows `doc_runs` — the record of what ran, never the
documents.

**The next turn is told what did not finish** (landed 2026-11-02, ADR-138; no schema change).
`history_for_model` now appends a `<calls-that-did-not-complete>` block to the *user* row of a turn whose
`tool_calls` rows carry `ok = 0`: the tool name, its scrubbed arguments, and this build's own sentence
about why — `refused_by_policy`, `cancelled_in_flight`, and the rest. This is the deliberate exception to
`agent/runtime.py`'s rule that a failed call is never fed back, and the rule stands: nothing here quotes a
server's traceback as a result. What is added is the thinner fact that a named call did not complete, which
a model that was blocked mid-job otherwise has no way to know. It hangs on the user row rather than the
assistant row because a turn stopped mid-call may have written no assistant row at all, and the
`<attached-files>` block already uses that row as its host for the same reason. It is built on the way out
and never stored, exactly like `INTERRUPTED_MARKER`. At most `HISTORY_UNFINISHED_CALLS` (**8**) are listed,
with a line counting the rest — one real turn on this machine made **71** calls.

**The dedupe stage answers two questions, not one** (landed 2026-11-01, ADR-128; no schema change). It
used to ask the store only — is this value already held, does it contradict a settled attribute — and
`summarise` appends its candidates to the run *after* `extract` filled it, so a summary restating a
candidate of its own job collided with nothing: neither row was a memory yet, and the journal got two
decidable proposals saying one thing. The stage now also asks the job, in code: a later candidate is a
restatement when its text is identical to an earlier one's (`normalise`, the same comparison as a held
fact) or when its meaningful words — `store/memory.py:fts_tokens`, the recall path's own stopword and
length filter — are a **subset** of an earlier candidate's, with a floor of three words below which the
subset test abstains. The direction is the safety: a statement that adds a word is kept, so the rule can
never trade a specific memory for a general one. A restatement is **dropped**, not parked, and counted
apart from `duplicates` — `DreamReport.restatements`, the `dedupe` stage's own detail line, and one
sentence in the panel — because "the store already holds it" and "this run said it twice" are different
facts about the same night.

Still **not implemented**: `links`. It was written into the plan before v1 shipped and has still earned
no query; `dream.link` produces proposals for a person to read, and nothing walks
a graph. There is no `audit` table either — the trail is `fact_revisions` and the
`decided_by`/`actor` columns, which is what the export and the explorer actually read.

**Retrieval, measured rather than asserted** (`scripts/memory-probe.py`, 45 facts, 39 turns,
thresholds fixed on 2026-10-14 and never moved since). Re-measured 2026-11-01, after ADR-129:
`hit@6` is **1.00** for turns that reuse a word, **1.00 for inflected ones** (0.83 before ADR-113),
**0.50 for a typo** (0.00 before it), **0.40 across languages** (0.00 before ADR-113, 0.20 before
ADR-129) and **0.11 for paraphrase** — unmoved by either fix, because paraphrase is semantic and
both were lexical. A turn nothing in the store answers still returns nothing **100%** of the time
(it was 60% before a stopword filter that had been written and never wired in — ADR-024), and that
number is the guard a fuzzy path would break, so it is read after every change to this path rather
than assumed. Recall costs p50 **0.13–0.17 ms** over 346 facts across three runs (printed, not
asserted), and the largest block measured is 642 characters of a 1 200 budget. The two open classes
are read as a licence to fix retrieval, not as a licence to install an embedding model: measured on
2026-11-01 the local server serves one chat model and answers `POST /v1/embeddings` with **404**, so
that step is a new dependency and a second model in the only inference slot — a decision, not a
milestone.

**A token is split on apostrophes before it becomes a query term** (ADR-129, landed 2026-11-01).
`_fts_terms` is the one place a turn's words are decided — `fts_query`, `fts_tokens` and therefore
`Match.why`, the typo path's vocabulary harvest and the dream pipeline's ADR-128 subset test all
read it — and it used to keep the apostrophe inside the token. `"l'assistant"` is an FTS5 **phrase**,
which the tokenizer reads as `l` standing next to `assistant`, so an elided word matched nothing at
all while the bare word matched the fact that holds it; that is why a French turn in the probe
reported a semantic gap it was not. Hyphens are left glued on a measurement, not a preference:
`"262144-token"` matches the value that holds it because index and query run the same tokenizer. The
cost is in the probe's own table — `other-language` precision **0.80 → 0.60**, because a turn that
now answers also answers with one neighbour carrying the same word.

**A recall query that matched nothing is asked once whether the words were mistyped (ADR-113).**
The trigger is an **empty result**, not a short query and not a low score: `related()` runs the
ordinary `fts_query` first, and only when it returns no rows do the tokens go looking for the
words the store holds. The candidates are harvested from the rows recall may return — not from the
FTS index, whose vocabulary is **stems** (`allerg`, `coffe`, `brief`), which is the wrong shape for
a distance test against a word a person mistyped — lowercased, and cached behind a
`(count(*), max(updated_at))` marker. A token is corrected when it is at least
`MIN_CORRECTED_LENGTH` (5) letters and **one** edit from a stored word, or when it is at least 6
letters, differs in length by at most **1**, sits **2** edits away, and shares all but the last two
characters of that word — the shape of an inflection, and the only reason `allergies` reaches
`allergic` while `computer` does not reach `commute` and `shorcut` does not reach `short`. At most
`MAX_CORRECTIONS` (3) per query, and the survivors are OR-ed into the **same** FTS expression, so
`bm25(facts_fts) * (1.0 + 0.3 * f.confidence)` still ranks, the status filter still filters, and
`Match.why` names the word that matched as well as the one that was typed. `search()` is left
alone: the explorer's box promises a substring scan of what was typed. A query that hits pays
nothing for any of this (**0.13–0.20 ms** at every store size, because the expansion never runs);
a query that misses pays a vocabulary scan that grows linearly — **0.91 ms** p50 at 180 distinct
words, **6.95 ms** at 8 119 — plus one harvest of the word list after any store change.

**No vector search in M5, and the lexical step the gate asked for has now been taken.** ADR-006
licenses a fix once a retrieval failure is measured; the classes measured below threshold in 2026
made the condition met — for *a* fix, not for an embedding model — and the step taken was the
lexical, inspectable one that the roadmap named, re-measured in the same harness. Two classes are
still below threshold (**paraphrase 0.11**, **other-language 0.20**), and they are below it for a
reason a word list cannot reach: they share no content word with the fact that answers them. A
model download, a dependency and a second index to keep in step have still not been approved
(DECISIONS.md ADR-006, ADR-024, ADR-113).

## 6. Configuration

Layered, later layer wins: built-in defaults → `%LOCALAPPDATA%\Maximus\config.toml` →
`MAXIMUS_*` environment variables → CLI flags → `data\settings.json`.

The last arrow is the layer this app owns (ADR-051), and it folds LAST, over a configuration that
has already taken the file, the environment and the flags: `__main__` calls `load_config` (which
folds env over the file), applies `--port`, and only then calls `fold_overlay` — at the very top of
`serve()`, before a single object is built from the configuration, which is what makes a staged
restart-required value real on the next launch instead of a fake success. A choice made through the
validated panel is the most recent choice this machine has, so it outranks the launcher's variables;
the four `REFUSED_FIELDS` are not in that layer at all, staged or not.

The rename (ADR-090) left two things this layering has to keep working. `JARVIS_DATA_DIR` is still read,
for one release, with a warning naming both spellings, and `MAXIMUS_DATA_DIR` wins where both are set.
And a `config.toml` that pins exactly the *old shipped default* wake and sleep phrases follows the name —
with an INFO line saying so and saying how to keep the old word — while a word a person typed is left
exactly as written. The data directory itself moves on a first start, before any store is opened or any
log path is resolved: `config.adopt_legacy_data_dir`, called at the top of `__main__.main()`, never
merging, never moving a directory that was chosen, and returning the old path when a move fails so the
run reads the history that is actually there.

```toml
[llm]
base_url = "http://127.0.0.1:8080"
model = ""                    # empty = discover from /v1/models
timeout_s = 120
max_retries = 2
max_tokens = 8192             # 2048 was measured too low for a reasoning model on this machine
temperature = 0.6
reasoning_effort = "auto"     # "none"|"low" verified against Strata; "auto" defers to it

[server]
bind_host = "127.0.0.1"       # widening needs MAXIMUS_ALLOW_NON_LOOPBACK=1 and logs a warning
port = 0                      # 0 = ephemeral; resolved endpoint handed to the shell
health_interval_s = 5.0
perf_interval_s = 2.0         # live (ADR-044): how often the sidecar reads the engine's
                              # /metrics for the panel. The engine samples about every 1.0 s,
                              # so this never reads faster than its source
ws_replay_size = 2048         # frames; a second, non-configurable ceiling of 32 MiB sits beside it
                              # (ADR-112) because 2 048 picture frames are eleven gigabytes and 2 048
                              # token deltas are 479 KB — the count is the tunable bound, the bytes
                              # are the safety one
parent_watch_s = 1.0          # how often the sidecar checks that its owner still exists
allowed_origins = [           # exact origins only, no wildcards (ADR-014)
  "tauri://localhost",        #   packaged build; a dev origin is added by whoever launches
]

[logging]                      # shipped
level = "INFO"                 # DEBUG | INFO | WARNING | ERROR
file = ""                      # empty = <data_dir>\logs\maximus.log
max_bytes = 2097152            # rotates
backup_count = 3               # the history that explains a crash
console = true                 # the shell prefixes and shows the sidecar's stderr

[voice]                        # M3 — shipped; these are the real field names and defaults
enabled = false                # opens the mic at launch; NOT a live setting (see below)
ffmpeg_path = ""               # "" = the copy the bundle carries, else PATH; a bad path is reported
powershell_path = ""           # "" = discover; the hosts are fixed scripts the backend spawns
capture_device = ""            # "" = the OS default mic (discovered); a bad name is an error
language = "fr"                # live — the language of the voice conversation, in both directions:
                               # what the recogniser is told to expect, which installed voice reads
                               # the answer, and which language the answer is written in. One
                               # setting and one precedence function (`VoiceConfig.spoken_language`)
                               # so the three cannot disagree; `""` puts per-segment detection back,
                               # which is what the default used to be and was measured losing
                               # (ADR-033). The list a UI may offer is not here: it is
                               # `spoken_languages` on the voice status frame, from the locales the
                               # speech engine in use reported for the voices it actually has
sample_rate = 16000            # restart-required
frame_ms = 30                  # restart-required
vad_threshold = 0.03           # live — measured against real room audio, see voice/vad.py
vad_open_ms = 180              # live
vad_hangover_ms = 1500         # live — how long a pause may sit inside one utterance; raised from
                               # 700 on 2026-10-16 because a real sentence was being cut in half
vad_min_speech_ms = 350        # live
max_segment_ms = 15000         # live — the hard ceiling, raised with the hangover and not after it
preroll_ms = 240               # restart-required
tts_engine = "piper"           # live: piper | system | openai | none. `piper` is the shipped default
                               # (ADR-101) — a local neural voice on CPU, one per language, chosen from
                               # `language` above. It is not a fallback chain: a build with no engine or
                               # no voice on disk reports which half is missing and stays silent rather
                               # than quietly becoming the Windows voice, and `system` stays selectable
                               # with its own host
tts_voice = ""                 # live; "" = the voice that speaks the language above. The names belong
                               # to the engine: a Piper voice is "fr_FR-siwis-medium", a Windows voice
                               # is "Microsoft Hortense Desktop"
tts_rate = 0                   # live, -10..10
tts_volume = 100               # live, 0..100
auto_speak = true              # live
wake_word = true               # live — wait for a name before speech becomes a request (ADR-048).
                               # **On by default since ADR-197** — the fresh-VM report was the room's
                               # speech starting conversations by itself, and the person ruled the
                               # gate on. The old reason stands as a cost, not a caution: with it on
                               # the recogniser runs on every utterance the room produces, since a
                               # word cannot be matched before it has been heard
wake_words = ["maximus"]        # live — what opens an exchange. Matched against the recogniser's
                               # text, not against sound: accents are folded, punctuation dropped,
                               # and a phrase must arrive exact or leading (see voice/wake.py)
sleep_words = ["merci maximus", "thank you maximus"]
                               # live — what closes it, exact or trailing. The asymmetry is
                               # deliberate and its cost is stated in ADR-048 item 3; both
                               # languages ship in the pair so a language guess that goes wrong
                               # cannot leave the microphone listening
wake_timeout_s = 0.0           # live, 0 or 2.0..600.0 — how long silence may sit inside an open
                               # exchange before it goes back to standby. **0 means never**: the
                               # exchange ends on the stop phrase and on nothing else, which is
                               # what "say the name, then talk" means to a person; the gap between
                               # 0 and 2 s is refused rather than rounded (ADR-048's amendment)
asr_timeout_s = 20.0           # restart-required
asr_engine = "whisper"         # live: auto | system | whisper | openai | none. The shipped default
                               # has named Whisper outright since ADR-198 — this machine's written
                               # value — and `whisper` asked for and missing is a reported problem,
                               # never a silent fallback. `auto` prefers Whisper where it is
                               # installed and its weights are present, because that is what the
                               # bench measured on this machine (ADR-032), and it keeps exactly that
                               # meaning for anyone who writes it.
                               # Live since ADR-019's table moved it: the pipeline rebuilds from the
                               # probe's certified answer rather than the process being restarted
whisper_model = "base"         # restart-required: tiny | base | small | medium | large-v3, and the
                               # panel offers all five because the field is a `Literal` — each one
                               # marked with whether this machine has its weights, and the row warns
                               # when the value it holds has none (ADR-056). Weights are fetched by
                               # hand with scripts/fetch-asr-model.py, or copied into the data
                               # directory on a portable bundle: nothing in the product downloads a
                               # model while it is running
whisper_language = ""          # restart-required; the advanced pin. `language` above wins when both
                               # are set, and `""` there falls through to this one — so this is the
                               # field for "recognise German no matter what the picker says", not the
                               # field the picker writes (ADR-033)
whisper_threads = 4            # restart-required, 0..32. 0 lets CTranslate2 take every core

[paths]                        # shipped: where the conversation database lives
data_dir = ""                  # default %LOCALAPPDATA%\Maximus; MAXIMUS_DATA_DIR overrides

[memory]                       # M5 — shipped; these are the real field names and defaults
enabled = true                 # live. Recall off stops memory being *used*; the store stays
                               # open, so what was already stored stays visible, correctable,
                               # exportable and deletable
recall_limit = 6               # live, 0..25 — how many facts one prompt may be handed
recall_max_chars = 1200        # live, 100..8000 — characters of memory one prompt may carry
remember_tool = true           # restart-required. Whether the model is offered a way to write
                               # into the user's memory is a capability, so it is decided
                               # before any tool is offered (ADR-019)
                               # There is deliberately no `embeddings` key: ADR-006 keeps the
                               # vector index out of this build, so there is nothing to switch.

[clock]                        # added 2026-11-01 (ADR-136) — the zone this process reads its wall
                               # clock in. Empty is the operating system's own, and that is what
                               # every wall clock in this tree meant before the section existed —
                               # and it is still the shipped default: an untouched install follows
                               # the machine it landed on, and a typed zone is a written choice
timezone = ""                  # live. An IANA name (`Europe/Paris`, `Asia/Tokyo`), or a fixed offset typed as `UTC`,
                               # `UTC+2` or `-05:30`; the row shows the offset re-spelled as
                               # `UTC+02:00`, because `clock.normalise_zone` decides the one spelling a
                               # person reads back. A name this build cannot resolve is **refused at the
                               # patch**, naming the value it tried — a typo that quietly fell back to
                               # the machine's zone would leave someone believing their 03:30 was
                               # somewhere else's. `tzdata` travels with the backend because Windows
                               # ships no zone database: measured 2026-11-01, every IANA name raised
                               # `ZoneInfoNotFoundError` in this project's own venv before the
                               # dependency was declared — every typed name relies on that
                               # dependency: re-measured 2026-11-17, `Europe/Paris` resolves in the
                               # venv and in the frozen bundle alike
daylight_saving = false        # live. One hour ahead of whatever the zone answers — a shift, not a rule
                               # about when a zone switches, so on a zone that keeps its own summer
                               # time it is a second hour on top. It is the only way to get summer
                               # time out of a fixed offset, and the setting's own sentence says what
                               # it does rather than letting the name imply more. It ships off, for
                               # exactly that reason: the extra hour is a person's deliberate
                               # decision, never something a default does to them
                               # What it reaches: both schedulers, the job store's `next_run_at`, and the
                               # transcript's timestamps. What it deliberately does not: the log's own
                               # stamps (a log is a post-mortem of the machine), the job panel's
                               # `datetime-local` control, and the job rows, which print `next_run_at`
                               # in UTC and say so. A patch re-arms both clocks; a run already in flight
                               # keeps the hour it started with

[dream]                        # M6 — shipped; these are the real field names and defaults
enabled = false                # restart-required. A background job that reads the whole
                               # conversation history and writes into memory is not switched on
                               # by absence of objection. It is off, and the journal stays
                               # readable anyway — a proposal someone already accepted has to be
                               # decidable on a build where the pass is off
schedule = "03:30"             # "HH:MM" read in the zone this process was told the time is — the
                               # machine's own while `[clock].timezone` is empty (ADR-136) — or "" for
                               # no automatic run. Deliberately not
                               # cron: a desktop assistant runs when the machine is on, and a
                               # schedule nobody can read is a schedule nobody trusts
catch_up = true                # the hour this machine was not awake for is made up at the next
                               # launch — off at 03:30 is the normal case for a desktop, and a
                               # schedule that silently skips those nights quietly does nothing.
                               # Live as a setting but read once at startup, so a change made
                               # today decides tomorrow; one run per launch, through the same
                               # idle gate, and the journal row says which hour it is making up
idle_only = true               # no turn in flight, no microphone open, nothing being spoken —
                               # because the inference server has one slot (ADR-001)
dry_run = false                # what the *scheduled* run does. A run asked for from the UI
                               # defaults to dry whatever this says
auto_commit = false            # restart-required, and the one capability question here: it
                               # decides whether a memory can enter the store while nobody is
                               # looking. Even on, a candidate that collides with something the
                               # user said is parked rather than committed, and a dry run commits
                               # nothing whatever this says. The journal panel carries the switch
                               # for it (ADR-058): the patch stages, the chip keeps showing what
                               # this process runs on, and the row says what the next launch will
                               # use
token_budget = 60000           # per job, counted from the provider's own usage report
max_episodes = 200             # records one job will read; the rest wait for another night
batch_episodes = 6             # episodes per extraction call — a context-window decision
max_proposals = 40
max_facts = 120                # existing memories one model call may be shown
max_tokens_per_call = 12000    # measured twice, and both measurements were failures: 2000 cut
                               # this machine's reasoning model off mid-array, and 6000 was a coin
                               # flip on the same call (one night spent exactly 6000 and produced
                               # no array; the same prompt replayed spent 5073 and produced six).
                               # 12000 completed a 26-episode night in 7 calls and 29 827 tokens.
                               # The parse rule turns a cut-off call into a failed stage rather
                               # than "found nothing", and says which limit it hit (ADR-026)
call_timeout_s = 240.0         # the same measurement: that call took 112 s; re-measured 2026-10-18
                               # at about 71 s per extraction call with the larger budget

[jobs]                         # added 2026-10-17 — shipped; these are the real field names and defaults
enabled = true                 # restart-required, and **on** by default, unlike `[dream].enabled`.
                               # A job calls the model with a prompt the person typed into the Jobs
                               # panel and writes its answer into a run row of its own, so the
                               # authorisation is the act of creating the job — and a default-off
                               # switch here would make the panel's own "next run" column a lie.
                               # What is *not* on by default is any capability the job did not ask
                               # for: its turn gets the same tool registry, the same five permission
                               # checks and the same approval cards as a typed turn (SECURITY.md §3).
                               # Restart-required because the clock is armed at launch — a settings
                               # patch that could arm a background caller of the model would be a
                               # capability switch whose weakest part is its own interface
idle_only = true               # live. The clock does not get to keep the machine's one slot
                               # (ADR-011): a due run waits and asks again every 2 minutes, and past
                               # a 30-minute wait it is recorded as `skipped` with the reason rather
                               # than queued invisibly or vanishing. A message typed while a job holds
                               # the slot stops that job — the person in front of the screen wins
                               # from both ends
catch_up = true                # live. An occurrence that passed while this machine was off or asleep
                               # is made up at the next chance: one per job per launch, through the
                               # same idle gate, and the run row names which occurrence it is making
                               # up. On by default because a desktop is asleep at 09:00 more often
                               # than it is awake, and a schedule that silently skips those mornings
                               # is a schedule that quietly does nothing
max_output_chars = 4000        # live, 200..100000 — characters of the answer kept in the run row.
                               # The whole answer streamed to the UI while it was being written; this
                               # bounds what the panel has to carry, and the cut is stated in
                               # `truncated` rather than left to be inferred from a length that
                               # happens to equal the cap
run_timeout_s = 600.0          # live, 10..3600 — how long one run may hold the inference slot.
                               # Generous against a typed turn (nobody is waiting on it) and bounded
                               # all the same, because a wedged provider must not occupy the
                               # machine's only slot until someone notices. The worst case is one
                               # provider pass with the tool loop — `[mcp].call_timeout_s` ×
                               # `[mcp].max_rounds` = 6 000 s at their defaults, the product doubled
                               # when ADR-198 moved the round default — and the default
                               # sits below that on purpose: a job that needs the whole tool
                               # budget is a job the person should raise this for. Raising
                               # `max_rounds` moves that product and this bound does not move with
                               # it, which is the reason there are two numbers rather than one
# log_file = "…"               # restart-required (the handler is open at launch). Absent means
                               # `<data dir>/logs/jobs.log` — one line per finished run, which is what
                               # the brief asks to be able to read with the panel closed. That file is
                               # pinned at INFO whatever `[logging].level` says, so quieting the
                               # console cannot silently delete the "when did it run" half of the
                               # record; the level still applies to `maximus.log` and the console
queue_workers = 2              # live, 1..8 — how many queued jobs may work at the same time (ADR-202).
                               # A job sent while every seat is taken is not lost: it waits `paused`, and the
                               # engine starts it on its own as a seat opens — pausing is the queue working,
                               # not a fault. Raising the ceiling lands on the engine's next decision; lowering
                               # it does not stop a running worker — the seat it holds is the record of a turn
                               # in flight — so the new number binds the next seat taken. The bound stops at 8
                               # on ADR-011's arithmetic: every worker holds a conversation and a tool runner,
                               # but the model's answers themselves take turns at the one inference slot, so
                               # more seats overlap the waiting, never the answering

[skills]                       # added 2026-10-17 — shipped; these are the real field names and defaults
enabled = true                 # restart-required, and **on** by default, like `[jobs].enabled` and
                               # unlike `[dream].enabled`. A skill injects words the person wrote or
                               # confirmed, into a turn they started, and the authorisation is the act
                               # of writing or activating it — so a default-off switch here would make
                               # the panel's own checkbox decorative. Restart-required because it
                               # decides whether the runtime is handed a skills hook at all, which is
                               # fixed when the runtime is built
# dir = "skills"               # restart-required. Absent means `<data dir>/skills`, one `<id>.json`
                               # file per skill — the shape the brief asked for, and the reason the
                               # panel prints the resolved path and offers a refresh button: these are
                               # files that can be written in an editor while the app runs. Refused as
                               # a live patch on purpose: a switch that could repoint the directory
                               # mid-conversation would be a way to make the assistant start following
                               # a different set of instructions without anyone restarting it
max_context_chars = 4000       # live, 200..32000 — the whole injected block, header included, not per
                               # skill. A skill longer than what is left is left out **whole** and
                               # counted in `omitted`: half an instruction is a different instruction.
                               # Characters and not tokens because nothing in this build counts tokens
                               # (no tokenizer ships — the gap list in TESTING.md), and a number the
                               # panel prints beside the prompt length it applies to is worth more than
                               # a precise figure nobody can check
distill_max_messages = 40      # live, 2..200 — how much of the conversation one distillation reads:
                               # the most recent rows, which is where "what was this about" is
                               # answerable from. Each row is cut at 2 000 characters with the cut
                               # marked, and the count is stated back in the proposal's `note` rather
                               # than left implicit
distill_timeout_s = 120.0      # live, 5..900 — one call, on the machine's only inference slot, which
                               # is also why a second distillation is refused instead of queued
distill_max_tokens = 1200      # live, 100..8000 — what that call may answer with. Small on purpose:
                               # the answer is one name, one line and one instruction, and a model that
                               # spends 8 000 tokens on it is writing an essay about the conversation
                               # rather than a skill

[mcp]                          # M4 — loaded, and every value below is the default
enabled = true
servers = ["playwright"]       # servers that *may* start; a name no config defines is a
                               # problem line, not a failure
connect_timeout_s = 30.0
call_timeout_s = 60.0
max_result_chars = 12000       # a page snapshot is routinely tens of kB; the truncation is
                               # stated inside the text the model reads
max_rounds = 100               # how many tool rounds one turn may take before the backend
                               # closes the loop and asks for an answer out of the results it
                               # already has. It was 6 until that was measured cutting off a turn
                               # that had run six *different* successful commands, and 12 until
                               # three flight-search turns burned all twelve (ADR-042 and its
                               # amendment); it sat at 20 until ADR-198 moved the shipped default to
                               # the 100 this machine had already written. Its upper bound was 60
                               # until someone asked for a
                               # longer job and the answer the panel gave was "sixty, and no
                               # higher"; it is 1..1,000,000 now, because the number is a length
                               # and not the thing that stops a runaway (ADR-063). A model going
                               # in circles is stopped by the repeat guard instead — the same call,
                               # same arguments, `repeat_limit` times, whatever this number says
repeat_limit = 3               # live (ADR-200) — how many identical asks one conversation may
                               # make before the guard closes the loop: the Nth ask is refused
                               # before its copy runs, so 3 lets a call be asked twice and 1
                               # refuses the second copy. This is the guard's own number moved
                               # onto the settings wire, not a new policy; the refusal is filed
                               # in `repeat_stops` (migration v16) and the security tab lists it
                               # with the command that repeated. 1..1,000,000 like the ceiling
                               # above: it counts asks, it does not decide them
register_tools = []            # a code-execution tool runs nowhere unless named here, *and*
                               # in [permissions].allow
classify = {}                  # name → effect, for a server this build has not read. The shipped
                               # default is not this empty since ADR-198: one constant,
                               # `config.DEFAULT_CLASSIFICATION`, carries 96 verdicts — every tool
                               # the bundled mail server advertises, the four desktop-server names
                               # the seed writes only inert, and `playwright:browser_evaluate` —
                               # byte for byte the map this machine had written, held in one place
                               # so the panel's picker and the default cannot drift apart. A name
                               # the map does not carry still gets the strictest treatment: the
                               # floor is unchanged

[mcp.pins]                     # the part that is not a courtesy: a package runner whose
playwright = "@playwright/mcp@0.0.83"   # version floats is refused, because the permission
                               # table is written against the tool list that version advertises

[permissions]                  # M4 — restart-required by construction: a patch that could
                               # relax these would make the policy's weakest part its own
allow = []                     # interface. Stricter wins when a name is in two lists
confirm = []
deny = []
approval_timeout_s = 120.0     # silence is a refusal, recorded as `expired`

[shell]                        # ADR-034 — the capability that lets `shell_run` be offered at all
enabled = false                # off in the shipped defaults; the repo's own data/config.toml turns
                               # it on because the person at that machine asked for it
shell_path = ""                # empty = discover: `pwsh`, then `powershell`, then the one in
                               # %SystemRoot%\System32. A path that is not a file is reported with
                               # the path in the message, never swapped for another shell
cwd = ""                       # empty = <data_dir>\workspace, created at launch. A starting point
                               # and not a boundary — an absolute path reaches whatever this
                               # account can reach, which is why [permissions] is the control here
headless = true                # DEPRECATED spelling of the switch in [session] below (ADR-035).
                               # Still read, and resolved onto [session].headed, so a file written
                               # before the rename keeps the windows it promised; nothing new writes
                               # it, and the settings panel no longer offers it as a second control
timeout_s = 60.0               # a command still running then is stopped with
                               # `taskkill /PID <pid> /T /F`, which was measured to take the child
                               # process with it where killing the shell alone does not
max_output_chars = 8000        # the bound is stated inside the text the model reads, so a cut-off
                               # tail is never reported as the end of a list

[session]                      # ADR-035 — the one visibility switch, over both halves
headed = true                  # the shipped default since ADR-198, this machine's written value:
                               # it watches its own console and its own browser work. false = no
                               # window anyone can watch: no console for the next shell command, no
                               # visible windows for the browser this build drives. The
                               # status-bar chip and the settings panel flip it. Live, because a
                               # process cannot be handed a window after it started — which is what
                               # separates it from the three [shell] entries above. The panel shows
                               # exactly one row for it, as a checkbox; the old name is translated
                               # on the way in and is not listed

[delegation]                   # ADR-028, built 2026-10-30 by ADR-102 — a specialist worker the
                               # model may hand a task to. Off by default, and off is the design:
                               # the worker is a program that already has a shell
enabled = false                # restart-required: no worker process is started by a settings patch
entry = ""                     # restart-required: the name of a row in <data dir>/mcp_servers.json.
                               # That row's own switch decides whether the program may run at all;
                               # this section only decides whether it runs *as a worker* — with a
                               # directory of ours, the kernel guard, and its tools held as code
                               # execution. A name with no row is a problem line listing the rows
                               # that do exist
working_directory = ""         # restart-required, and required when `enabled` is true. Absolute,
                               # and **never created**: a path that does not exist, is not a
                               # directory, or refuses writes is a problem line naming it, because
                               # silently making one would turn a typo into a worker standing
                               # somewhere nobody chose. Whether it takes writes is asked with a
                               # temp file, not assumed from `is_dir()`
timeout_s = 300.0              # live, read per call: one delegation's wall-clock budget. Read for
                               # that one server, so `[mcp].call_timeout_s` keeps meaning what it
                               # meant for every other row — a limit measured against a browser is
                               # not a limit for a shell
max_output_chars = 8000        # live: characters of the worker's answer the model reads, with the
                               # cut stated inside the text. The one exception to
                               # `[mcp].max_result_chars`, and the only place that exception lives
max_per_turn = 1               # live: how many delegations one answer may make. Checked *before*
                               # the approval card is raised, so a turn that has spent its budget
                               # never sees a card for a call that is already refused
inference = "external"         # restart-required. `external` means the worker brings its own
                               # engine, and a row whose own declared environment names the endpoint
                               # *this* process is asking — one of five exact base-URL spellings,
                               # compared against the resolved engine address, not against a string
                               # in a file — is refused at startup, because Strata answers one
                               # request at a time (ADR-001). `shared` is accepted as a setting and
                               # refused with that reason: the config has to say which one it is,
                               # and the answer cannot be "either"
```

**What this file does not carry.** `AppConfig` knows `llm`, `server`, `paths`, `logging`,
`voice`, `mcp`, `permissions`, `memory`, `dream`, `jobs`, `skills`, `shell`, `delegation`,
`session`, `browser`
and one top-level key `system_prompt` (a string, empty by default, live; what it may not be used
for is argued in `SECURITY.md` §3) — nothing else — and it does not forbid
extra keys, so a section written by a newer build is ignored rather than fatal. That was checked
on this machine by loading a file with a `[future]` section: accepted, ignored, and neither an
error nor an attribute. It is a hand check, not a test — worth pinning if a section ever needs to
be tolerated on purpose. Three other things people expect to find here are not config at all:

- **What the machine has** — capture devices, synthesis voices, the Piper voice files on disk, the
  locales each of them reports, and the recogniser installed — is never configured.
  `voice/availability.py` asks at startup and advertises only what answers (ADR-021). A configured
  path that does not exist is reported, not ignored. What the person *wants* out of that inventory is
  a setting: `[voice].language` picks a language, and it is resolved against the discovered locales of
  the engine in use (`voice_for("fr")` → `"fr_FR-siwis-medium"` under the shipped Piper engine and
  `"Microsoft Hortense Desktop"` under `system` on this machine; `voice_for("de") → None` under both).
  The direction of that dependency is the whole rule — the setting names a language and the machine
  decides which voice answers, never the other way round, and the picker can only offer codes that
  frame already admitted to (ADR-033).
- **Where a bundle's own weights are** is an environment question, not a preference:
  `MAXIMUS_MODEL_DIR` points at a model directory that travelled with the build, and a frozen
  sidecar finds one next to its own executable without being told (ADR-032). It is not in
  `config.toml` because it describes where the *program* was unpacked, which changes when the
  folder moves, while the settings file lives in the data directory and outlives the app.
- **Reduced motion** is the UI following the OS: `prefers-reduced-motion` in `theme.css` and
  `CoreView.tsx`. There is no `[ui]` section.
- **The core's look is the window's, not the process's.** `state/preferences.ts` keeps it in the
  WebView's own `localStorage` (`maximus.core.style`) instead of as a settings patch: the sidecar has
  no idea what the canvas looks like, and a picker that reverts when a round trip is refused is
  worse than no picker. Two windows on one machine are allowed to look different. The cost is on
  purpose — it does not follow the person to another profile or machine, and it is gone when site
  data is cleared — and a stored value that is not a style this build can draw falls back to
  `hologram` rather than reaching a renderer with no builder for it (ADR-049). Still no `[ui]`
  section: the one control that changes the canvas is drawn by the canvas's own component.
- **What the settings drawer is showing you is not a setting either** (ADR-143). Its search box holds a
  phrase in component state and narrows the rows the `session.hello` already carried: no command, no frame,
  no wire field, nothing written anywhere. The rule lives entirely on the page and reads only text that row
  already sent — its path, its label, its `help` sentence, its option **values**, the placeholder the page
  draws — and deliberately not its `value` (a credential's value never travels here, so a value search would
  be true for most rows and vacuous for those) nor its `option_notes` ("not downloaded (~1.5 GB)" is a
  sentence about the machine, and `1.5 GB` measured zero rows). This is the same standing rule that moved
  `HINTS` out of the panel and put the option list on the wire: the page holds no second source about a
  setting, so there is no synonym table and no ranking to drift. What it bought is two numbers measured in a
  real drawer: the Whisper size picker sat **28 rows / 1 594 px** below the row that reads `whisper-1` and
  **0 px** inside a **503 px** drawer at `scrollTop 0`; after typing `whisper size` it is **192 px visible**
  at `scrollTop 0` (**2 of 127** rows). What stays outside it is the restart banner — staged plans are
  computed from the whole report, never from the filtered view — and the naming and adjacency half of what the
  author asked about in the same breath, which the next bullet says is now the backend's job (ADR-144).
- **The order of the rows is decided in the backend, not in the drawer** (ADR-144). `describe()` walks
  `described_paths()`: every section alphabetical, and `voice.` in one hand-written order — microphone, then the
  recogniser, then the language and the boundaries of an utterance, then the wake words, then the speaker —
  spliced into the same slot alphabetical order already gave it. The page sorts none of it, and tests pin both
  ends: the panel draws the order it was handed, and `describe()` emits exactly `described_paths()`. Two
  properties keep the hand-written list safe to carry: a path the list forgot is **appended**, never hidden, and
  `voice.` sorts as one contiguous run, so re-ordering inside it cannot shift another section — both asserted
  against the config's own field sets rather than against the constant (ADR-084). Measured in a real window on
  2026-11-04: the Whisper size picker moved from **28 rows / 1 594 px** below the row that reads `whisper-1` to
  **0 rows / 12 px**, with every other section still in its old slot.
- **`voice.enabled` is refused as a settings patch** (`settings.py`,
  `test_opening_the_microphone_is_refused_as_a_setting`): a control that opens a microphone
  belongs to the user's click, not to a preference write. The four wake settings are the other side
  of that line and are live (ADR-048) — they change what happens to speech *after* a microphone
  that is already open, so renaming the word, adding an alias or shortening the window never opens
  a device. `test_the_wake_settings_are_live_while_the_microphone_switch_is_not` pins both halves
  of that distinction in one test.

Secrets are never stored in `config.toml`. The WebSocket token is generated per launch
and lives only in memory plus the shell handshake.

## 7. Process and lifecycle

1. `Maximus.exe` (Tauri) spawns the sidecar with `--port 0`, the origins it intends to serve
   the UI from (`--allow-origin`, ADR-014), and the pid the sidecar should treat as its
   owner (`--watch-parent`, ADR-020).
2. Sidecar binds `127.0.0.1:0`, mints a 256-bit token, writes one JSON line to stdout:
   `{"port":54321,"token":"…","version":"0.2.0","protocol":1,"bind_host":"127.0.0.1"}`.
   A malformed or missing line is a startup failure, not a default.
3. The shell reads that line, opens the window, and injects the endpoint into the
   WebView via an injected script — never a URL query string that could be logged.
   The same script is re-injected on every page load, because a reload creates a new
   document and would otherwise leave a healthy window waiting for an endpoint it no
   longer has.
4. WebSocket connections without a valid single-use ticket are closed with 1008 before the
   upgrade completes. The two clocks arm after the socket surface exists and before the first
   connection is served — a run that started before anyone could reach the socket is a run nobody
   could cancel — and arming is also what closes the run rows a killed process left behind, so the
   first `session.hello` already tells the truth about what ran.
5. On window close the shell signals the sidecar, which stops **the two clocks first** — the job
   clock, then the dream clock, because a run mid-model-call holds the provider the runtime is
   about to close, and stopping the clock is what turns "the backend stopped while this run was in
   flight" into a written run row instead of an orphan the next launch has to guess about. Then it
   releases every open approval (a
   turn parked on a card nobody will answer would otherwise have shutdown waiting on a future
   forever), closes the voice pipeline, cancels the active turn and stops the health loop, then
   closes the MCP sessions **last** — closing them before the turn would turn an orderly
   shutdown into a tool error — and exits within a bounded grace period
   (`timeout_graceful_shutdown = 5`). A dream job's checkpoint is not part of this sequence either:
   it is written at stage boundaries by the pipeline itself (`dream_jobs.stage`, shipped with M6), so
   a run that dies mid-stage resumes at the last boundary and a shutdown that stops the clock first
   leaves a `running` row that the next launch closes with its checkpoint kept. *(measured: `scripts/mcp-probe.py` asserts `connected_after_shutdown:
   []`, and that check failed when it was first written — the hub used to keep reporting every
   server as connected after shutdown.)*
   On Windows the kill target is the process that actually holds the port: the venv's
   `Scripts\python.exe` is a redirector whose child binds it (measured — killing the
   redirector takes the child with it; wrapper launchers like `uv run` are not used).
6. **Lifetime is owned from both ends** (ADR-020). The shell watches the child with
   `try_wait` every 250 ms and restarts it with a bounded backoff (500 ms → 8 s; it gives up
   after 5 consecutive crashes and tells the page why rather than respawning a broken
   install forever), and a child that lived 60 s resets that budget instead of counting as
   another crash. The child watches the shell's pid and stops itself through uvicorn's
   `should_exit` when that pid stops existing — a killed shell runs no handler, so a child
   that waits to be told is a child that never stops. A restarted backend has a new port and
   token, which the shell re-injects; the connection layer re-reads the injected endpoint on
   every attempt, so the page recovers without a reload. *(measured —
   `scripts/supervision-probe.mjs`)*
7. Crash recovery: the SQLite WAL is replayed on next open. *(measured)*
   `scripts/persistence-probe.mjs` kills a backend with `TerminateProcess` — no shutdown
   handler runs — opens the file read-only from outside the process, and starts a second
   backend that reads the log back. A dream job left in `running` would be marked
   `interrupted` and resumed from `checkpoint`; that half is M6 and is not implemented.
   A **job run** row left in `running` is closed the moment the clock arms on the next launch —
   `cancelled`, with `error` saying the process that started it is gone and the schedule continues.
   It is not believed: a row claiming a run is in flight would keep the panel showing a run nobody
   is running and refusing to start a new one. *(measured:
   `test_start_closes_the_rows_a_dead_process_left_behind`)*
8. **The MCP children are the one process layer this build does not watch** *(measured 2026-10-31,
   ADR-121)*. The shell watches the sidecar (item 6); the sidecar does not watch the servers it started —
   `mcp/client.py` has no exit watcher and no reconnect, and `connected` comes from `self._statuses`, which
   only the close path clears. Kill one worker and nothing is logged, the panel keeps reading
   `connected · 21 advertised` through its own `refresh servers`, the dead server's tools stay in the model's
   list, and the next call fails in **1 ms** with `tool_error` instead of waiting out
   `[mcp].call_timeout_s`. The other servers keep answering — a `playwright` call ran `ok in 495 ms` while
   `windows-mcp` was gone — so the cost is bounded to that row, and the way back is `turn off` then
   `turn on`, or a restart. A `streamable-http` row has no child to kill and reaches the same state by a
   different route (ADR-133): its task ends when the connection ends, `connected` comes from the same
   `self._statuses`, and there is no reconnect on either transport — stated from that code path, not
   measured, because no test has dropped a live MCP connection and watched the panel afterwards.
   **Left unfixed on purpose:** whether to restart a dead server, mark it failed, or
   take its tools away is a decision, and ADR-121 records the state without making it.
9. **Each MCP child enforces file rules of its own that this build never sees** *(measured 2026-10-31,
   ADR-122)*. The browser row starts `@playwright/mcp` with no `--allow-unrestricted-file-access`, and that
   server's own bundle blocks navigation to any `file:` URL and resolves an upload's `paths` against **its**
   cwd and its `--output-dir` (`data\browser`) and nothing else. Maximus learns none of this: a refusal of
   either kind arrives as a tool result, logged as `ran playwright_browser_navigate: refused in 2 ms —
   tool_error` with no `mcp:` line, because the server answered rather than raising. So the permission table
   in `mcp/registry.py` and the card it writes are **not** the only file boundary on a browser call — the
   child has a second one, narrower, that no Maximus document used to state and no Maximus setting opens.
   The hub's own gate is a class gate too: `confirm_first` looks the **tool** up, so the card's sentence about
   sending a file "to a page outside this machine" is shown for a call aimed at `127.0.0.1` as readily as for
   one aimed at the internet.
   **Amended 2026-11-02 (ADR-138), because the two roots this sentence named were not the two roots the
   child had.** "Its cwd" was whatever directory the sidecar happened to be started in — `backend\`, in
   development — because `BrowserProbe.server_spec` set no `cwd` and the child inherited the parent's. So the
   narrower boundary the row calls reassuring included the source tree: a headed search turn that called
   `browser_find` with a relative `filename` wrote `rrd-page.yml` (63 819 B), `rrd-prices.txt` (54 503 B) and
   `rrd-snapshot.txt` (27 019 B) next to `maximus/`, and **45** such files — page dumps, snapshots and
   screenshots from turns run between 2026-10-16 and 2026-11-02 — were sitting in `backend\` beside **5**
   PyInstaller `*.spec` files, **39** of the 50 tracked in git. `--output-dir` was never the answer: it governs the artefacts the server names for
   itself, while a `filename` argument is resolved by `workspaceFile` against `options.cwd`
   (`playwright-core` 0.0.83 bundle, 66732-66736). The browser `ServerSpec` now sets `cwd` to the same
   `data\browser` it already passes as `--output-dir`, so there is one directory these files can land in and
   `browser/scratch.py` owns it: emptied when a conversation ends, when one is deleted, and at startup
   before any server is pointed at it.
10. **The visible browser runs a script this build wrote, and that script acts without asking anyone**
    *(ADR-089, measured 2026-11-02 by ADR-139)*. `browser/consent.py` writes `consent.js` into
    `data\browser` and `browser/discovery.py` names it on the child's command line as `--init-script`, headed
    only and only when the installed `@playwright/mcp` manifest says it can take the flag. That makes it the
    one piece of this build's code that runs **inside a page**, before the page's own scripts, on every
    navigation and every DOM mutation — and its clicks never reach the permission table, the approval card,
    the call log or `REPEAT_LIMIT`, because they are not tool calls. It is bounded by four predicates in its
    own text (an acceptance word at the head of the control's label, no cost word in it, a consent-shaped
    ancestor within eight hops, and no `href` that could move the window), and since 2026-11-03 by three more
    rules about what a click would **do** to the window and by a per-document click budget (ADR-141, below).
    It is the person's own request, recorded in `docs/SECURITY.md`. What that boundary does not do is bound a **loop**: on 2026-11-02 the
    first three predicates agreed on a consent vendor's own wordmark, one of those anchors had
    `href=/fr/banniere-relative-aux-cookies/` — the page it was already on — and the page's own console log
    counted **1 035** clicks, **3 122** init-script installs and about **450** reloads in **103 seconds**
    while the tool call waiting on it timed out at 30 003 ms. The fourth predicate is what that measurement
    bought, and that predicate had a hole of its own, closed the next day (ADR-141, 2026-11-03): the same
    search looped on a second page, where the control was a consent-download badge carrying
    `target="_blank"` and an **empty** `href`, sitting inside a modal the site's own stylesheet takes out of
    the layout — **57** documents in **69.2 s**, **193** clicks, **0** refusals. `movesWindow()` now reads
    `target` before it reads `href`, and counts an empty `href` as the destination it resolves to;
    `hiddenByLayout()` refuses a control reporting a 0×0 box inside a `display:none` ancestor while still
    clicking Didomi's measured 0×0 button, which has no such ancestor; and `CLICKS_PER_DOCUMENT = 3` bounds
    the rescan that had reached **1 035** clicks. That budget bounds **one document** — a new tab runs a fresh
    copy of the script with a fresh count — so a loop that crosses documents still belonged to the browser
    process, and it was still clicking **71 s** after its turn was cancelled. Item 11 is what reaches that one.
11. **A cancelled turn's pages are closed by a call this process makes, not by a tool the model can reach**
    *(ADR-140, 2026-11-02)*. Cancellation stops this process — the agent loop, the provider stream, the call in
    flight — and has never reached a page, which is how the same search left tabs opening for **21.4 s** after its
    Stop. `browser/stop.py` is the brake: when a turn ends `cancelled_by` `user` or `timeout` **and** its recorded
    tool calls name the browser server, the backend asks that server for one `browser_close`. One call, not one per
    tab — `browser_tabs action=close` closes a tab at a time against a page measured opening one every **1.24 s**.
    Not a server restart: `[browser].isolated` is on by default, so there is no profile on disk to preserve, and the
    next `browser_navigate` starts a fresh browser (measured by `scripts/browser-stop-probe.py`, not assumed). The
    hook is a coroutine-taking function handed in by `__main__`, so `agent/runtime.py` never learns the word
    `playwright`; it runs in its own task held in `TurnRuntime._stops`, so `cancel_and_settle`'s **5 s** ceiling is
    never extended by a browser's answer and a second Stop press cannot cancel it; and `STOP_TIMEOUT_S` (**2 s**) is
    pinned below that ceiling by a test. It is not offered to the model and does not pass the permission table or the
    ledger — it removes capability rather than granting any — and it is logged with the sentence it answered, so
    "nothing was asked" and "it was asked and the server would not answer" are different lines.

### Development layout

| Launcher | What it does |
|---|---|
| `scripts/dev.ps1` | Strata preflight (never starts it), backend on an ephemeral port, Vite on `127.0.0.1:5180`, writes `app/.env.local`, deletes it on exit; the backend is told to watch the launcher's pid, so closing the terminal cannot leave it listening either |
| `scripts/dev-tauri.ps1` | the same preflight, then `npm run tauri dev`; optionally opens the WebView2 devtools port (ADR-015) |
| `scripts/gates.ps1` | the seven offline gates in one command (ADR-104): each tool runs in the directory its invocation is pinned to, output goes to its own log under `dist\gates\`, the exit code is read with no pipeline in between, and a gate that exits 0 without printing a recognisable summary line **fails** rather than passing. It runs no probe, no live test and nothing that needs a window or a staged bundle, and says which tiers it did not reach. A relative `-LogDir` is resolved against the repository, not against the directory the next gate runs in, and ANSI colour escapes are stripped from a log before its summary line is matched — the same green vitest run reaches this parser plain from an interactive shell and coloured through a pty, and the coloured shape used to be reported as "no summary line matched" |
| `scripts/mcp-capture.py` | the only writer the committed tool-server captures have (ADR-105, ADR-106): starts all three servers this build assembles — the two shipped rows through `uvx`, the browser server through `node`, its pin read from the installed package rather than from a row — through the product's own wiring in a throwaway `MAXIMUS_DATA_DIR`, and writes `fixtures/mcp-captures/<server>-<pin>.json` (21 desktop, 38 search, 25 browser tools). It refuses a tool with an empty `inputSchema` (naming it) and refuses any command line resolving under `dist\portable`, because a server started in the packaging stage holds it open against the next packaging run; the shipped rows additionally have to name `uvx`, or the capture would be of a bundle rather than of the pin. Machine paths are stored as `<node>` / `<browser>` / `<data-dir>` with a `command_note` saying so, so the file is readable — and reproducible — on another machine. `--check` re-runs it and compares against the committed bytes apart from the timestamp. It calls no tool and opens no browser: `tools/list` is the whole of what it measures |

Both sync the environment with `uv sync --inexact`, and the flag is the point. uv's default sync
*uninstalls* what the project does not declare, and the speech tier is an optional extra: measured
2026-10-19, launching `dev-tauri.ps1` after a `-Whisper` build had removed `faster-whisper`,
`ctranslate2` and `onnxruntime` from the venv that build installed, and the window logged
`recogniser system:MS-1036-80-DESK of 1 available` with every weight still on disk — ADR-055's
failure reached from the other side, a library missing rather than a bundle built without it.
`--inexact` leaves what the developer installed alone; `scripts/package.ps1` still syncs exactly,
adding `--extra whisper` only when `-Whisper` was asked for.

Port **5180** is chosen because 5173 belongs to another project on this machine; the
launchers read the port from `vite.config.ts` so the backend's allowlist and the dev
server cannot drift apart. `strictPort: true` is deliberate: a second dev server silently
landing on 5181 would not match the origin the backend was told to accept (ADR-014), and
the failure would surface as a dead link rather than as a named conflict.

Both launchers also default `MAXIMUS_DATA_DIR` to `<repo>\data` unless it is already set, so
test turns and dev conversations never land in `%LOCALAPPDATA%\Maximus` — the path the
packaged app will use for the user's real history. `data/` and `logs/` are git-ignored.

## 8. Packaging strategy (M7)

Portable folder, resources read-only, data writable, no dependency on a system
Python/Node/Rust. What `scripts/package.ps1` stages today, measured on this machine:

```
Maximus/
  maximus.exe                  the Tauri shell; the built frontend is inside the binary,
                              not shipped as files, because that is how Tauri embeds it
  maximus-backend/             PyInstaller *onedir* sidecar (Python 3.13) — a folder, and
    maximus-backend.exe        one process: the one-file bootloader re-execs itself, which
    _internal/                puts a different pid on the loopback port than the one the
                              shell holds, and a killed shell then leaves it listening
    help/                     the generated reference, read by the sidecar's own help route
    models/whisper/           the recogniser's weights, staged beside the exe so the frozen
    models/piper/             sidecar finds them without being told — on every build since
    models/rag/               2026-11-03 (ADR-142); -NoWhisper leaves the first out, -NoPiper
                              the second, -NoRag the third (ADR-164). The rag entry is a
                              *trimmed* Hugging Face cache — `refs`, `trees`,
                              `files_metadata.json` and the snapshots with their links
                              resolved into real bytes — because a payload cannot carry a
                              link, and a naive copy writes the same 137 MB graph three times
  tools/                       node.exe plus the pinned Playwright packages and the skill
    node.exe                   fetcher — every build stages those; -Browser adds the MCP
    node_modules/              server and CLI, and the .cmd wrappers run them
    *.cmd
    mcp/python/                with -McpTools: a standalone CPython 3.14.3 with windows-mcp
      python.exe               in its own site-packages. The one shipped server row names this
                              interpreter, so switching it on needs no uv and no download
                              (ADR-095). Until 2026-11-14 this environment also carried
                              noapi-google-search-mcp, and this line held that row's library
                              pins as ONE number across the uvx line and the lock — playwright
                              1.64.1, chromium build 1248 on both paths (ADR-182). The search
                              row retired with its driver (ADR-183); the law it taught — pin
                              whatever decides a runtime artefact, at the number the other path
                              already holds — stands for every uvx row.
    ms-playwright/             with -BrowserCache: the newest chromium-* build in the
      chromium-<rev>/          machine's browser cache — the wrap's pick-by-highest, which it
                              went back to when the row that needed a second half left
                              (ADR-183; since ADR-182 it had been check-by-wanted against the
                              staged environment's own browsers.json, headless_shell twin
                              included). This is what `maximus\browser\discovery.py` prefers
                              over the account cache and hands to the node browser server as
                              `--executable-path`. ~437 MB
    ffmpeg/                    the microphone's ffmpeg, on every build since 2026-11-03
      ffmpeg.exe               (ADR-142): the LGPL shared build `fetch-ffmpeg.ps1` staged, its
      *.dll                    seven libraries, its licence text and a note naming where the
      LICENSE.txt PROVENANCE.txt  bytes came from — ten files, 155 260 458 bytes. -NoFfmpeg
                              leaves the folder out and the readme says so
  readme.txt / start.ps1      what the bundle is, and a checker that runs it
  build-info.json             which commit this directory came from
  THIRD-PARTY-NOTICES.md      the licence texts of what ships, not a table of names
```

Three corrections to the first draft of this section, each found by building it rather than
by drawing it. The sidecar is a **folder**, so it travels as a `bundle.resources` entry and
not as an `externalBin`. On Windows those resources install **next to the executable** —
`tauri-utils` returns the exe directory as the resource directory there — so there is no
`resources/` subfolder, and `sidecar.rs` searches `<exe dir>\maximus-backend\`. And there is no
`schema.sql` to ship: the schema and its migrations are Python (`store/db.py`,
`store/migrations.py`), which is one reason the frozen build starts at all. The four-layer
config and the writable data directory stay outside the bundle, at
`%LOCALAPPDATA%\Maximus` — a portable folder that writes next to itself would be two installs
sharing one Program Files directory.

Strata and its model weights are **not** bundled — Maximus connects to the user's running
server, and that rule has not moved. Voice is where the "nothing is downloaded" rule from the
M3 plan has a door in it: those bytes arrive by a command a person runs, or by a build that stages
them beside the application. What never arrives is a download from inside the running product —
and since 2026-10-30 the *bundle* stages the voice on every build rather than waiting to be asked:

- **The default install still downloads nothing for voice.** The System.Speech recogniser
  (`MS-1036-80-DESK`) and the System.Speech voices are the machine's own assets, and the two helpers
  the pipeline spawns — ffmpeg and `powershell.exe` — are *located*, never installed. Since
  2026-11-03 (ADR-142) ffmpeg has three answers and the report says which one won: a configured
  `voice.ffmpeg_path` — and nothing when it names something that is not a file — then the copy that
  came with the build (`MAXIMUS_FFMPEG_DIR`, else `tools\ffmpeg\ffmpeg.exe` under the bundle root),
  then `PATH`. `powershell.exe` is still located on `PATH`. A machine that installs the project's
  default dependency set from a checkout has no
  `data/models/`, no Whisper anywhere in it and **no speech output**: the default engine is Piper
  (ADR-101), its extra is not in that set and no voice is on disk, so the startup line and the
  settings row name which half is missing and the answer stays on screen. The status bar says which
  recogniser it is using.
- **The second recogniser is an optional extra, fetched by hand.** `uv sync --extra whisper`
  adds 245 MB of distributions; `scripts/fetch-asr-model.py base` puts 145 MB of weights under
  `<data>/models/whisper`. Nothing in the running product downloads either: `load_model` passes
  `local_files_only=True`, so a misconfigured size is an error rather than a 145 MB fetch in the
  middle of a conversation (ADR-032).
- **Every bundle carries it, and the weights with it.** Since 2026-11-03 the recogniser is staged on
  every build — `-NoWhisper` is how a build asks for none, the same shape `-NoPiper` has used since
  ADR-101 — and `scripts/package.ps1` stages `models\whisper` inside the sidecar folder, where the
  frozen executable finds it without
  being told, and then refuses to call the build finished until that executable has loaded the
  model and answered one second of silence. Only `refs` and `snapshots` travel: the cache keeps its
  payloads in a content-addressed `blobs` directory and links each snapshot file into it, so a copy
  that walks the whole repository writes the same bytes twice — measured at **295 766 789 bytes
  staged for a 147 883 848-byte model**. Nothing on either side reads `blobs`: the loader looks for
  `snapshots/*/model.bin`, and a revision resolves through `refs`.
- **Speech output is the same shape, and it is the default.** `uv sync --extra piper` adds
  `piper-tts`, `onnxruntime` and `numpy`; `scripts/fetch-piper-voices.py` puts **63 MB per voice** —
  two files each, weights and config, both checked against a pinned sha256 at a pinned commit of
  `rhasspy/piper-voices` — under `<data>/models/piper`. `voice/tts_piper.py` opens a path it was
  handed and has no code path that reaches a network, which is the same rule
  `local_files_only=True` enforces on the input side. `scripts/package.ps1` stages `models\piper`
  beside the sidecar executable on **every** build — `-NoPiper` is how a build asks for no speech
  output, and then `readme.txt`, `start.ps1` and the settings row all say so — and its last step runs
  that executable's `voice --synthesise` against an empty data directory, refusing to call the build
  finished until it has loaded a voice and produced two sentences — measured here: exit **0**, two
  chunks at 22 050 Hz mono 16-bit, **101 888 bytes**. A bundle assembled by that script has never been
  built whole, so that sentence is measured on the sidecar and not on a bundle.
- **The microphone's ffmpeg is now the same shape, and it is the default too** (ADR-142).
  `scripts/fetch-ffmpeg.ps1` is the only place the bytes are downloaded — a dated, immutable
  `autobuild-…` tag of BtbN's **LGPL shared** build, hash-verified against a sha256 this machine
  measured itself, because no upstream checksum asset exists for these releases — and it stages
  **ten files, 155 260 458 bytes** into `dist\.tools\ffmpeg`: `ffmpeg.exe`, the seven DLLs it links
  against, `LICENSE.txt` and `PROVENANCE.txt`. `ffprobe.exe` and `ffplay.exe` are in the archive and
  are not staged; nothing in this product calls either. `scripts/package.ps1` never downloads: it
  copies that directory into `tools\ffmpeg`, refuses a build machine that has not run the fetch
  script, refuses one missing the licence text or the provenance note, and **fails if the staged
  copy's version banner differs from the one the same binary printed before PyInstaller started** —
  the check that catches a staged directory that was hand-edited or swapped. `-NoFfmpeg` builds a
  bundle that needs an ffmpeg on the machine it ships to, and `readme.txt`, `start.ps1`, `doctor.ps1`
  and the probe all say which case they are looking at. The bundle's own copy beats a `PATH` copy,
  which is a deliberate behaviour change for anyone who installed ffmpeg on purpose:
  `voice.ffmpeg_path` still beats both, and the voice report names which of the three answered.
  Carrying the binary also means reading what it writes, and the two builds on this machine spell the
  same listing two ways: the installed one writes `[dshow @ 000001d8b7e4a1c0] "Microphone (USB 2.0
  Camera)" (audio)` under a `DirectShow audio devices` header and exits **1**, the bundled n9.0.2
  writes `[in#0 @ 000002052fc20600] "Microphone (USB 2.0 Camera)" (audio)` in one flat list — no
  header, `(video)` and `(none)` entries interleaved, a third-party filter's own logging pushed
  between them — and exits **0**. So `capture.py:_DEVICE_LINE` anchors on the `(audio)` suffix and
  reads the bracketed prefix as "some ffmpeg log context": that prefix is an internal name which
  changed between builds, and requiring it to say `dshow` made a staged bundle report a machine with
  two microphones as having none. Both shapes are fixtures in `tests/test_voice.py`.
- **`[voice].language` is a request, on both engines.** Whisper is told which language to expect;
  the Windows host is *chosen* by it, from the culture decoded out of each installed recogniser's
  `MS-<lcid>-` id, because `RecognitionCulture.Name` comes back empty on this runtime. A language no
  installed recogniser speaks is a problem line naming what *is* installed, not a quiet fallback
  (ADR-055).

`LICENSES.md` — generated by `scripts/license-report.py` — lists the shipped third-party
dependencies, and it is generated from the environment it is run in. Every build ships
faster-whisper, CTranslate2, ONNX Runtime, PyAV and NumPy, so its notices must be generated from an
environment that has the extras or the file will describe a smaller build than was shipped. Since
2026-11-03 the generator also writes two sections it cannot read metadata for: one for the ffmpeg
inside `tools\ffmpeg` — which is not a distribution, so the tag, the asset name, the sha256, the
staged byte count and the **LGPL-3.0-or-later** text are read back out of
`scripts/fetch-ffmpeg.ps1` and out of the staged `LICENSE.txt`/`PROVENANCE.txt` rather than restated
by hand, so the inventory cannot drift from the script that downloaded the bytes — and one for the
recogniser's weights, generated from a listing of the snapshot directory, which is how the sentence
"no licence file among them, of any spelling" stays true instead of going stale. Every bundle that script
builds ships `piper-tts` — **GPL-3.0-or-later**, which is why the dependency is an optional extra
rather than a core one while the licence question stays flagged rather than settled (SECURITY.md §8) —
and `onnxruntime`, and the generated file carries its own section for the two voices, each by name,
sha256 and corpus licence, because a voice file is not a distribution and the generator would
otherwise say nothing about it (ADR-101).

**Not settled here, and not claimed:** the licences of the *distributions* are what
`license-report.py` reads from the installed metadata; the licences of the **weights** are not in
the snapshot the fetch produced (`config.json`, `model.bin`, `tokenizer.json`, `vocabulary.txt` —
no licence file of any spelling), and no licence review of the model files has been done. The
repository the script names — `Systran/faster-whisper-<size>` — is what a review would start from.
What ADR-142 changed is only the *visibility*: carrying the weights on every build moves that gap
from "a flag someone chose" to "what every bundle ships", and the generated `LICENSES.md` now says
so out of a directory listing. The same applies to ffmpeg's sha256: it is this machine's own
measurement of the bytes it downloaded, cross-checked against the version banner the binary prints,
because the release it comes from publishes no checksum asset. The project's own terms are settled —
**MIT**, since ADR-103 — and `LICENSE` is staged into the bundle beside the notices file.
