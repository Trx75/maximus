# Maximus

A local-first versatile AI desktop assistant for Windows: an animated holographic core, spoken
conversation, a local (or your own) LLM, persistent memory, MCP tools behind an explicit
permission table, scheduled jobs and a background job queue, and an opt-in overnight
consolidation pass ("dream") and a full RAG documents database.

Nothing in the core feature set leaves the machine on its own: no cloud account, no
telemetry, no remote endpoint you did not name. Name one — an API engine or a remote MCP
server — and Maximus sends your conversation and your tool calls there, and nowhere else.

![The main window: the animated core and its telemetry beside the conversation, with the panel chips along the top](images/Main_window.png)

This project has been entirely written by Claude code using Strata inference engine and the Qwen3.8 Flash Next model (IQ3_s) under my specification and a lot of iteration and tests.

It is recommended to use it with Strata inference engine and a model sized for your system capabilities plus the Qdrant vector database engine running in Docker.

<<<<<<< HEAD
# Whar's next ?
=======
# What's next ?
>>>>>>> ed304f4 (Maximus — initial public tree)

This project is intended to be forked and start a new life on its own (with you !)
I won't maintain but maybe I will accept PRs.

## What is in the box

- **The window.** A Tauri (Rust) shell drawing an animated core over a React app. The Python
  backend ships beside it as a supervised sidecar: the shell spawns it, watches it, and
  restarts it if it dies mid-session.
- **The model.** One setting picks the endpoint. The default engine is an OpenAI-compatible
  local server you run yourself (`strata` on `127.0.0.1:8080` — not part of this repo);
  `llm.engine` also takes `anthropic`, `openai`, or a custom base URL. Maximus deliberately
  never starts, stops or reconfigures the local server.
- **Voice.** Push-to-talk or wake-word standby: the microphone opens only when you tell it
  to and stays closed while the assistant speaks. Speech in through the machine's own
  recogniser or faster-whisper; speech out through Piper on CPU, one voice per language.
  Nothing downloads itself — a model or a voice is a file you fetched, once, by a script.
- **Memory.** A store that records who said each memory and keeps both halves of a
  contradiction instead of overwriting one; the model is handed at most 6 memories, labelled
  as data. Retrieval can use a local embedding model you fetched.
- **Tools.** MCP servers you configure with a search and install feature directly in the app — refused when their version floats — with every tool
  classified by what it *does* and gated by a permission tier you can read and edit in the
  panel. A round ceiling and a same-call repeat guard end runaway loops without throwing
  away the work already done, and every call writes one auditable line to the log.
- **Skills.** A skill is one plain-text instruction file. The panel writes, edits and toggles
  them, and can (opt-in) search a public index and fetch one — fetched skills arrive
  switched off, with the address they came from. Also embedded a search and install feature directly in the app.
- **Jobs.** Scheduled jobs with recurrence, plus a background queue with a worker-count knob:
  hand a task to the queue, keep talking, and a banner announces when the worker finishes or
  needs you.
- **Dream.** An overnight pass over your conversations that offers the model no tools at all
  and files what it finds as proposals with a reason and a citation. Off by default; nothing
  becomes a memory until you accept it.
- **Documents.** Store your own document in the optionnal RAG system and let your agent retreive informations from them; nothing leaves your computer.
- **Map.** Visualize your documents corpus as a 3D semantic interactive 3D map and serach for information directly inside it.

![The map view: 625 indexed documents plotted as constellations of their shared embedding space — a star is a file, a galaxy is a subject](images/RAG_visualization.png)

## Requirements

| | |
|---|---|
| Windows 11 | the product is Windows-only (WebView2, `winsound`, System.Speech) |
| uv | the Python sidecar; Python 3.13 (`>=3.13,<3.14`) |
| Node LTS | the app (`npm ci`), the fetch scripts, the smoke harness |
| Rust (stable) + MSVC linker | the Tauri shell; `doctor.ps1` finds the linker via `vswhere` |
| An inference endpoint | any OpenAI-compatible server, or an API key for a hosted engine |
| A local vector database | Qdrant running as a docker container for personnal RAG and 3D semantic views |
| Optional, fetched by scripts you run | ffmpeg, Whisper weights, Piper voices, the MCP runtime env |

`pwsh -File scripts\doctor.ps1` prints what this machine has and what it lacks, and installs
nothing — a machine with no local server and no microphone can still build and launch, and
the status bar says so.

## Run it

```powershell
.\scripts\dev.ps1          # backend + Vite, endpoint wired into app/.env.local
.\scripts\dev-tauri.ps1    # the real window (the shell spawns the sidecar itself)
```

Or by hand, in separate terminals:

```powershell
cd backend; uv sync; uv run maximus serve --port 0   # prints {"port":…,"token":…}
cd app;   npm ci; npm run dev                        # reads app/.env.local
```

The speech stack, retrieval and MCP tools work only as far as the machine has the pieces;
each gap is reported in the status bar and by the CLI:

```powershell
uv run --project backend maximus voice   # what this machine's speech stack can do
uv run --project backend maximus mcp     # which servers are found, pinned or refused
```

## Build a release

```powershell
.\scripts\package.ps1         # the PyInstaller sidecar + built app, staged into dist\
.\scripts\make-installer.ps1  # the NSIS setup exe, from the staged directory
```

They print what they stage and what they fetch; the portable directory and the setup exe are
what they produce.

## Tests

```powershell
cd backend; uv sync; uv run ruff check; uv run mypy; uv run pytest
cd app;     npm ci;   npm run test        # vitest; the type check runs inside npm run build
cd app\src-tauri; cargo test
```

The corpus is a few thousand pins and each one states a sentence about behaviour. The
conventions that keep them honest (and the machine-state failures they will show) are in
[docs/TESTING.md](docs/TESTING.md).

## Layout

```text
backend/     Python sidecar: agent loop, settings service, stores, voice, MCP, jobs
app/         React UI + Tauri (Rust) shell
scripts/     dev launchers, doctor, asset fetchers, packaging, help-site generator
docs/        ARCHITECTURE · SECURITY · TESTING · DECISIONS
help/        generated in-app help pages (scripts/help-site.py regenerates them)
fixtures/    captured inputs the tests read
```

## Reading

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — the standing design: every setting, every
  wire message, every table, and the laws the code follows.
- [docs/SECURITY.md](docs/SECURITY.md) — the trust model, and what is and is not verified.
- [docs/TESTING.md](docs/TESTING.md) — how the suites run and what they refuse to fake.
- [docs/DECISIONS.md](docs/DECISIONS.md) — why the `ADR-nnn` citations sprinkled through the
  code read the way they do.

The reasoning in this tree lives where the rule lives: a comment that cost a debugging
session says so, with the measurement that settled it.

## License

MIT — see [LICENSE](LICENSE). Third-party runtime licences are collected in
[LICENSES.md](LICENSES.md).

Copyright (c) 2026 trx75
