# Testing

Three suites, one law: **a test states a sentence about behaviour, and it fails before the
behaviour exists.** When a change lands, the tests written for it are shown red first, at
their own mechanism, and only then green — a test that went green before its implementation
tested a fixture, not a feature, and gets rewritten.

## The suites

Backend (the corpus — the bulk of the pins):

```powershell
cd backend
uv sync
uv run ruff check          # lint
uv run mypy                # types (the roster covers tests/ too)
uv run pytest              # the corpus; the summary line is the result
```

Run the bare `uv run pytest` spelling: the `-q` variant on this setup can swallow the
"N passed" count line, and the count is the evidence. A targeted run is
`uv run pytest tests/test_x.py::test_name`. `tmp_path`-heavy tests need `--basetemp` pointed
**outside any git working tree** — one of the pins asks `git` what repo a fixture file sits
in, and a basetemp inside the repo answers with the wrong origin.

Frontend (vitest + the type check):

```powershell
cd app
npm ci
npm run test               # vitest run
npm run build              # tsc -b && vite build — the type check runs here
```

Run vitest from `app/`, not from the repo root: the root spelling resolves the stylesheet
`?raw` imports against the wrong cwd and grades a real file as empty.

Rust shell:

```powershell
cd app\src-tauri
cargo test
```

Generated docs:

```powershell
python scripts\help-site.py    # regenerates help/ from the settings schema + help text
```

The corpus pins the page and setting counts of the generated help pages, so a settings
change regenerates them as part of the change.

## Conventions the corpus relies on

- **Pins name their mechanism.** An assertion carries the sentence it defends as a message;
  a failure should point at the rule, not at a stack frame.
- **Fixtures move with the schema.** Migrations, wire frames and the help counts are pinned
  by hand-named lists — a new table or field deliberately reddens those pins, because the
  list *is* the sentence someone wrote about the state.
- **Real components, fake networks.** The corpus drives the real settings service, real
  stores, real reducers, real WebSocket frames; only the model and the vendors are faked.
  Network-facing behaviour is verified against the vendors by hand, not in the corpus.
- **Nothing sleeps.** Timers are driven by injected clocks, so the suite runs in seconds.
- **Machine state is reported, not papered over.** A red that comes from the machine (a
  non-English console's message strings, a broken `%TEMP%` ACL) is named as such in the
  report and left red rather than "fixed" by weakening the pin.
