#Requires -Version 7.0
<#
.SYNOPSIS
    Build the sidecar, the notices file, and a directory that runs without this repository.

.DESCRIPTION
    Three artefacts, in the order they depend on each other:

      1. `dist\sidecar-dir\maximus-backend\` — the Python backend frozen by PyInstaller, from
         `backend\packaging\maximus-backend.spec`. A directory rather than one file because the
         one-file form spawns a second process, and the process the shell holds is then not the
         process holding the loopback port. Measured: 2 processes and a survivor after a kill,
         against 1 process and nothing left, with the smoke probe saying 40/42 versus 43/43.
      2. `dist\THIRD-PARTY-NOTICES.md` — the licence *texts* of what the build contains, from
         `scripts\license-report.py --notices`. MIT, BSD and ISC require the text to travel; a
         table of names does not travel.
      3. `dist\portable\Maximus\` — a directory that runs with no Python, no Node, no Rust and no
         repository: the release shell, the sidecar folder and the notices file beside it, in the
         layout Tauri's own Windows bundle produces. `tauri-utils` resolves the resource directory
         to the executable's own folder on Windows, so `sidecar.rs` searches there and nowhere
         else; staging it anywhere else would test a shape no shipped build has.

    Step 3 embeds the page, so the page is built here first: `cargo build --release` reads
    `app\dist` (tauri.conf.json's `frontendDist`) and embeds whatever is sitting in it, and
    `beforeBuildCommand` only runs for `tauri build`, which this script does not run. Building it
    from the source being packaged is also what makes the release bundle pass through `tsc`. The
    step moves `app\.env.local` aside while it runs and then refuses a `dist` holding a source map
    or that file's session token — both were measured in the bundle this repository was about to
    ship, and both travel into whoever receives the folder.

    What this script deliberately does not do:

      - it does not build an installer, and it will not start the network fetch one needs. The
        NSIS target and the `bundle.resources` entries live in
        `app\src-tauri\tauri.bundle.json`, an overlay merged by `--config`, and they are *not* in
        `tauri.conf.json` on purpose: Tauri resolves resource paths at compile time and fails the
        build when one is missing, which would make `cargo test` depend on `dist\` — a directory
        this script produces and git ignores. That overlay is not how the release gets an
        installer either: `npm run tauri -- build --config src-tauri\tauri.bundle.json` packages
        `dist\sidecar-dir\maximus-backend` and recompiles the shell, so its payload would not be
        the bytes this script staged. The installer is `scripts\make-installer.ps1`, which wraps
        the directory below file for file and keeps the fetch — a pinned, hash-checked NSIS
        compiler — in its own hands.
      - it does not sign anything. An unsigned build is reported as unsigned rather than implied.
      - it does not touch the user's configuration and does not start Strata.
      - it writes almost nothing outside `dist\`, and the two files that are the exception are named
        where they happen: `help\settings.html` and `LICENSES.md` are generated artefacts that live
        in the tree, so their generators write them there. A build that changes either one prints a
        warning saying the committed copy had drifted; the bundle carries the regenerated file.
      - it does not claim the bundle works. Run `scripts\portable-probe.mjs` against the result;
        that is what measures it.

    Every build stages the skill fetcher into `tools\` next to the staged app: the pinned `skills`
    CLI the skills panel searches the public index with and installs from, the seven packages it
    depends on, and a `node.exe` — because a bundle that expected a system Node.js would only work
    on the machine that built it. It is behind no switch because the panel offers that search on
    every build, and it decides whether to offer it by finding that file at launch: a bundle that
    shipped without it would spend its whole life saying "no skill fetcher on this machine", which
    is a sentence this script is in a position to prevent. Measured 2026-10-25: `skills@1.7.4` plus
    its closure is 4.3 MB across 8 packages. A `skills.cmd` wrapper runs the same copy by hand.

    `-Browser` stages the browser tooling into that same `tools\`: the pinned `@playwright/mcp`
    server Maximus drives, the pinned `@playwright/cli` the person drives from a terminal, and the
    `playwright`/`playwright-core` they both depend on — sharing the one `node.exe` the fetcher
    above already staged. Two wrappers (`playwright-cli.cmd`, `playwright-mcp.cmd`) run them with
    that node. The packages are *copied* from this repository's `node_modules`, never fetched: a
    packaging step that ran `npm install` would put a network dependency and a moving version
    inside a build.

    `-BrowserCache` additionally copies one Playwright-managed chromium build out of the machine's
    browser cache into `tools\ms-playwright\`, which is where `maximus\browser\discovery.py` looks
    before the machine's own cache. It is a separate switch because it is 437 MB (measured
    2026-10-15, chromium-1248), and because it is not what makes the browser tools work on this
    machine: the MCP server is handed `--executable-path` and the CLI uses the installed Chrome
    channel, both measured, so a bundle without a staged browser still browses wherever the machine
    has a browser. What the staged one buys is a machine that has none.

    `-McpTools` stages the Python environment the shipped tool-server row runs out of
    (ADR-095; the second row this environment used to carry, google-search with its
    `noapi-google-search-mcp` and its python `playwright`, left the product on 2026-11-14 —
    ADR-183): a standalone CPython 3.14 with `windows-mcp` in its
    own `site-packages`, copied from `dist\.tools\mcp\python` — which
    `scripts\fetch-mcp-env.ps1` fills from `backend\requirements-mcp.txt` — into
    `tools\mcp\python`. `maximus\mcp\bundled.py` looks there before it will write a bundled
    command line into `mcp_servers.json`, and refuses when the versions do not match the rows.
    It is a switch rather than always-on because of its size: 644.6 MB in 13 612 files measured
    2026-10-26, against the 154.7 MB the same `-Browser` bundle measured without it the same day.
    What it buys is the difference between the row a person can
    switch on and the row that needs `uv` installed and a first-run download from PyPI. Like the
    browser cache and the whisper weights, it is *copied*, never fetched, and a `-McpTools` build
    that cannot find the environment — or finds it at versions the rows do not pin — fails here
    rather than shipping rows that will not start.

    The local speech recogniser (faster-whisper, ctranslate2, onnxruntime, PyAV) goes into the
    sidecar on **every** build since 2026-11-03, and the weights go next to the sidecar executable,
    where `maximus\voice\whisper.py:shipped_models_dir` looks for them. `-NoWhisper` takes it out,
    and the reason that flag exists is size rather than doubt: the recogniser's dependencies are
    245 MB of distributions before PyInstaller lays them out, on top of ~145 MB of weights per size,
    against the 44.3 MB a plain bundle measured on 2026-10-14. It moved out from behind `-Whisper`
    for the reason ADR-101 gives about the voice: `[voice] asr_engine` defaults to `auto`,
    `voice\availability.py` resolves `auto` to whisper whenever the extra and the weights are both
    present, and so the product already preferred whisper while the recipe that could make that true
    was a flag someone had to remember. Forgetting a flag is not a decision — and pinning
    `asr_engine = "whisper:base"` instead would have deleted the Windows fallback, which is the
    other half of what `auto` means. Two rules apply here
    that apply everywhere else in this project:

      - it never downloads a model. The weights must already be in the data directory
        (`scripts\fetch-asr-model.py base`); a packaging script that fetched 145 MB on its own
        would be a network dependency inside a build;
      - a build that carries the recogniser and cannot find the extra, or the weights, or cannot
        *load* them in the frozen executable, fails the build. `-NoWhisper` is the answer when that
        is what you want; silence is not. A bundle whose microphone quietly answers in a different
        language than the one it was built to hear is the failure mode this whole project exists to
        prevent.

    The last step of a build that carries the recogniser runs the frozen sidecar against an empty
    data directory and asks it to recognise one second of silence. An empty data directory is the
    point: the only weights that build can load are the ones it ships.

    The local neural speech output (piper-tts, onnxruntime, numpy) and the two voices the product
    names — `fr_FR-siwis-medium` and `en_US-lessac-medium` — are staged on **every** build: the
    engine's dependencies go into the sidecar and the voice files go beside the sidecar executable,
    where `maximus\voice\tts_piper.py:shipped_models_dir` looks for them. `-NoPiper` takes them out,
    and the reason it exists is cost rather than doubt: 45 MB of `piper` (19 MB of it espeak-ng
    data) and 43 MB of onnxruntime before PyInstaller lays them out, plus 63 MB of weights per
    voice, on a build machine that has no use for speech at all.

    What is behind no switch is the *engine*: `[voice] tts_engine` defaults to `piper`, and an
    engine with no voice does not quietly fall back to the Windows one — the settings row names
    which half is missing (ADR-101). A bundle that ships the engine and not the voice is therefore
    a silent product, which is why the voice moved out from behind a flag: the flag was the only
    thing standing between a release and a window that answers in writing only, and forgetting it is
    easy. A `-NoPiper` build says so out loud instead — in the readme header, in `start.ps1` and in
    the settings panel — and the way to give one a voice is `scripts\fetch-piper-voices.py` into the
    data directory, or `tts_engine = "system"` to speak with a voice Windows installed.

    The same two rules as `-Whisper`:

      - it never downloads a voice. The pair must already be in the data directory
        (`scripts\fetch-piper-voices.py`), and a build that fetched 126 MB on its own would put a
        network dependency inside a release;
      - a build that cannot find the extra, or the voices, or cannot *load* one in the frozen
        executable, fails the build. `-NoPiper` is the answer when that is what you want; silence
        is not.

    The last step of a build that carries the voices runs the frozen sidecar against an empty data
    directory and asks it to synthesise two sentences without playing them. An empty data directory
    is the point again: the only voices that build can load are the ones it stages.

    The microphone's ffmpeg goes into `tools\ffmpeg\` on **every** build since 2026-11-03, which is
    where `maximus\voice\capture.py:shipped_ffmpeg` looks before it looks on `PATH`. No build of
    this recipe ever carried one: the standing risk written down on 2026-10-23 (ADR-084) was a
    portable bundle reaching a machine with no ffmpeg and nobody able to tell why the microphone was
    dead, and what that milestone shipped was *instructions* — readme sections 2 and 7, and a line
    in `start.ps1` naming the copy it found. This is the binary. `-NoFfmpeg` leaves it out, and then
    the risk is back on the machine the bundle ships to, which is a choice someone has to type.

    The same two rules as the recogniser and the voices:

      - it never downloads ffmpeg. The files are copied from `dist\.tools\ffmpeg`, which
        `scripts\fetch-ffmpeg.ps1` fills from one pinned, hash-checked release; a build machine that
        has not run that script is refused before PyInstaller starts, because a packaging step that
        fetched 155 MB on its own would be a build whose output nobody can name;
      - a build that cannot find that directory, or cannot *run* the copy it staged, fails the
        build — and the step that runs the *frozen sidecar* then asserts that the shipped executable
        reports the staged path and says it came from the bundle. `find_ffmpeg` preferring the bundle
        is unit-tested; that the bundle-root walk lands on `tools\ffmpeg` from two levels below the
        bundle root is a fact only a PyInstaller layout can answer.

    `LICENSE.txt` and `PROVENANCE.txt` are staged beside the exe and named in the artefact list,
    because the copy is an LGPL build: the licence text and a pointer to the source are what has to
    travel with it, and a folder of seven DLLs that lost both still runs perfectly.

    `uv` goes into `tools\uv\uv.exe` on **every** build since 2026-11-07 (ADR-154), which is where
    `maximus\mcp\bundles.py:find_uv` looks before it looks on `PATH`: the tool panel installs
    `.mcpb` tool-server bundles, and a manifest that says server type `uv` needs a uv on the
    machine — its launch line is `uv run`, and `find_uv` names exactly that file. There is no
    `-NoUv`, and that is deliberate: uv ships unconditionally, the way `node.exe` does, and a
    switch that lets a build forget the binary is how a bundle reaches a machine that can be told
    its uv-type bundles have no runtime to start. The prerequisite is the ffmpeg one:
    `scripts\fetch-uv.ps1` fills `dist\.tools\uv` from one pinned, hash-checked release — its
    sha256 is read from the release's own `.zip.sha256` asset, an upstream attestation rather than
    fetch-ffmpeg.ps1's self-measured hash — and this script copies that directory and refuses a
    build machine that has not run the fetcher. The archive holds `uvx.exe` and `uvw.exe` too and
    neither is staged: nothing in this product calls them. The release zip carries no licence
    text, so the fetcher also fetches `LICENSE-APACHE` and `LICENSE-MIT` (uv is dual-licensed
    Apache-2.0 OR MIT, hashes pinned) and `PROVENANCE.txt` is written beside them; all three are
    staged and named in the artefact list, because an exe that lost all of them still runs
    perfectly and that is exactly the loss this list catches.

    The retrieval extra (`fastembed`, `huggingface_hub`, `onnxruntime`) and the 131 MB of
    `nomic-embed-text-v1.5-Q` weights go into the sidecar and beside it — `models\rag` next to the
    executable, where `maximus\rag\embedder.py:shipped_cache_dir` looks — on **every** build since
    2026-11-09 (ADR-164), and `-NoRag` takes them out. On by default for the reason the voice rows
    give about their engines: `[rag] enabled` is a row a person can switch on in the settings
    panel, and an installed machine has no `uv`, no venv and no route to `uv sync --extra rag`. A
    build that left the payload out shipped a capability switch that cannot be switched on at all.
    `pypdf`, which the PDF extractor imports, is a *core* dependency rather than part of the extra
    (ADR-161), so it travels on a `-NoRag` build too; what the flag decides is the embedder and its
    weights, and a `-NoRag` bundle then answers `find_spec is None` and the panel says the extra is
    not installed.

    The same two rules as the recogniser and the voices:

      - it never downloads the weights. They must already be in the data directory
        (`scripts\fetch-embedder-model.py`), and the build stages a **trimmed** copy of that
        cache — snapshots, refs, trees and metadata, every link resolved into real bytes — because
        a Hugging Face cache holds its bytes twice over: measured 413,325,656 bytes for the cache
        this machine downloaded against 138,016,942 for the tree that stages, and an installer
        cannot carry a link that points outside the payload anyway;
      - a build that carries retrieval and cannot find the extra, or the weights, or cannot
        *embed a sentence with the frozen sidecar*, fails the build. `-NoRag` is the answer when
        that is what you want; silence is not.

    The last step of a build that carries retrieval runs the frozen sidecar against an empty data
    directory and asks it to read one sentence out of a PDF it wrote itself, and then to embed one
    sentence at the width the collection is created with. The second proof is the one a directory
    walk cannot give: this payload dies in an onnxruntime that will not start, in a cache layout the
    loader cannot resolve, or in a `spawn` child of a frozen executable re-entering its own entry
    point, and all three look identical on disk.

.EXAMPLE
    pwsh -File scripts\package.ps1                # the default: hears, speaks, and carries its own ffmpeg, uv and node
    pwsh -File scripts\package.ps1 -SkipSidecar    # re-stage without rebuilding the backend
    pwsh -File scripts\package.ps1 -NoWhisper      # no local recogniser; Windows speech recognition instead
    pwsh -File scripts\package.ps1 -Whisper -WhisperModel tiny   # a different weight, still staged
    pwsh -File scripts\package.ps1 -NoPiper       # no speech output at all, and the bundle says so
    pwsh -File scripts\package.ps1 -NoFfmpeg      # no bundled ffmpeg; the machine's own copy has to be on PATH
    pwsh -File scripts\package.ps1 -NoRag         # no embedder and no weights: the panel says the extra is not installed
    pwsh -File scripts\package.ps1 -Browser       # bundle the Playwright server, the CLI and node
    pwsh -File scripts\package.ps1 -Browser -BrowserCache   # and a chromium build for a bare machine
    pwsh -File scripts\fetch-mcp-env.ps1                   # fill dist\.tools\mcp\python (fetches)
    pwsh -File scripts\package.ps1 -McpTools      # copy that environment into the bundle
    pwsh -File scripts\fetch-ffmpeg.ps1                    # fill dist\.tools\ffmpeg (fetches)
    pwsh -File scripts\fetch-uv.ps1                        # fill dist\.tools\uv (fetches)
#>
[CmdletBinding()]
param(
    [switch]$SkipSidecar,
    # Accepted, and now what every build does — the same shape as `-Piper` below, for the same
    # reason, since 2026-11-03.
    [switch]$Whisper,
    [switch]$NoWhisper,
    [string]$WhisperModel = 'base',
    # Accepted, and now what every build does. Kept rather than removed: a release built by someone
    # typing the flag they remember should not fail on a parameter name, and a silent no-op is worse
    # than one that says what it now means.
    [switch]$Piper,
    [switch]$NoPiper,
    # The microphone's ffmpeg. On by default since 2026-11-03, with the same escape hatch: a build
    # machine with no network cannot fill dist\.tools\ffmpeg, and that is a reason to leave it out
    # of a build, not a reason to fail one.
    [switch]$Ffmpeg,
    [switch]$NoFfmpeg,
    # The retrieval payload: the `rag` extra's packages and the 131 MB of embedder weights. On by
    # default since 2026-11-09 (ADR-164) for the reason the two voice rows give — `[rag] enabled` is
    # a row a person switches on in the panel, and an installed machine has no route to
    # `uv sync --extra rag` — with the same escape hatch for a build machine that has no weights.
    [switch]$Rag,
    [switch]$NoRag,
    [switch]$Browser,
    [switch]$BrowserCache,
    [switch]$McpTools
)

$ErrorActionPreference = 'Stop'

# The voice stopped being a flag on 2026-10-30, for the reason ADR-101 gives about the engine:
# `[voice] tts_engine` defaults to `piper`, an engine with no voice refuses to fall back to the
# Windows one, and so the only thing between a plain `package.ps1` and a silent product was whoever
# remembered to type `-Piper`. Forgetting a flag is not a decision, so the decision moved into the
# recipe and the escape hatch is spelled `-NoPiper`.
if ($Piper -and $NoPiper) {
    Write-Error '-Piper and -NoPiper are the same question answered twice; pick one'
    exit 1
}
if ($Piper) {
    Write-Host '  note  -Piper is what every build does now - use -NoPiper to leave the voice out' -ForegroundColor Yellow
}
$Piper = -not $NoPiper
# The recogniser stopped being a flag on 2026-11-03, and the reason is the same shape: `[voice]
# asr_engine` defaults to `auto`, `voice\availability.py` resolves `auto` to `whisper:<size>`
# whenever the extra and the weights are both present, and so the product preferred whisper while
# the only build that could carry it was one where someone typed `-Whisper`. A default that depends
# on a flag is a default that ships as an option.
if ($Whisper -and $NoWhisper) {
    Write-Error '-Whisper and -NoWhisper are the same question answered twice; pick one'
    exit 1
}
if ($Whisper) {
    Write-Host '  note  -Whisper is what every build does now - use -NoWhisper to leave the recogniser out' -ForegroundColor Yellow
}
$Whisper = -not $NoWhisper
# And the microphone's ffmpeg, on the same footing: `[voice] ffmpeg_path` is empty by default, so
# whichever copy a bundle stages is the one the product uses. Leaving it out puts the ADR-084 risk
# back on the machine the bundle ships to, which is legitimate on a build machine with no network
# and is not legitimate as an accident, so it is a flag and not a failure.
if ($Ffmpeg -and $NoFfmpeg) {
    Write-Error '-Ffmpeg and -NoFfmpeg are the same question answered twice; pick one'
    exit 1
}
if ($Ffmpeg) {
    Write-Host '  note  -Ffmpeg is what every build does now - use -NoFfmpeg to leave it out' -ForegroundColor Yellow
}
$Ffmpeg = -not $NoFfmpeg
# And the retrieval payload, on the same footing since 2026-11-09. `[rag] enabled` is a capability
# switch the settings panel already draws, and ADR-160 shipped it off *and* restart-required
# precisely because a default that cannot start is worse than no default; the other half of that
# rule is that a switch which cannot be switched on by an installed machine is not a switch at all.
# Forgetting a flag is not a decision, so the decision lives in the recipe.
if ($Rag -and $NoRag) {
    Write-Error '-Rag and -NoRag are the same question answered twice; pick one'
    exit 1
}
if ($Rag) {
    Write-Host '  note  -Rag is what every build does now - use -NoRag to leave the embedder out' -ForegroundColor Yellow
}
$Rag = -not $NoRag
$root = Split-Path -Parent $PSScriptRoot
$dist = Join-Path $root 'dist'
$stage = Join-Path $dist 'portable\Maximus'

# Where the weights are read from, by the same rule the application uses — with one addition
# copied from the dev launchers rather than invented here: `dev.ps1` and `dev-tauri.ps1` both run
# against `<repo>\data`, so on this machine the weights live there and not in %LOCALAPPDATA%.
# A packaging step that looked in its own default directory would report "no weights" about a
# model the person fetched an hour ago into the one the app actually reads.
$dataDir = if ($env:MAXIMUS_DATA_DIR) { $env:MAXIMUS_DATA_DIR }
elseif (Test-Path -LiteralPath (Join-Path $root 'data')) { Join-Path $root 'data' }
else { Join-Path $env:LOCALAPPDATA 'Maximus' }
$modelCache = Join-Path $dataDir 'models\whisper'
$modelRepo = "models--Systran--faster-whisper-$WhisperModel"
# The Piper voices follow the same rule about which directory is *this* machine's, and a flatter
# layout: `models\piper\<name>.onnx` plus its `.onnx.json` sidecar, which is what
# `maximus\voice\tts_piper.py:models_dir` builds and what `shipped_models_dir` looks for beside the
# frozen executable. No Hugging Face cache structure here, because nothing resolves a revision —
# the fetch script verified the bytes and wrote the two files.
$voiceCache = Join-Path $dataDir 'models\piper'
# The embedder weights, same rule about which directory is this machine's, and the HF cache layout
# the fetcher wrote into it: `maximus\rag\embedder.py:cache_dir` builds `models\rag` inside the data
# directory, and `shipped_cache_dir` looks for the same `models\rag` beside the frozen executable.
# The staged copy is a *trimmed* one — `scripts\fetch-embedder-model.py --stage` — because an
# unpacked Hugging Face cache points its snapshots at a blob store outside the payload, and NSIS
# copies a link as a dead file.
$ragCache = Join-Path $dataDir 'models\rag'

# cargo lives in ~/.cargo\bin, which a non-interactive shell here does not always carry.
$env:PATH = "$(Join-Path $env:USERPROFILE '.cargo\bin');$env:PATH"

function Step([string]$What) { Write-Host "`n== $What" -ForegroundColor Cyan }

# Every question this script asks the project environment is asked with `--no-sync`.
#
# `uv run` synchronises the environment before it runs anything, and `uv sync` is exact: an
# environment that had the `whisper` extra comes back without it. Measured on this machine — the
# `-Whisper` pre-check below ran `uv run` with no `--extra whisper`, uninstalled the extra it had
# gone there to confirm, reported it as missing, and told the person to reinstall it; the help-site
# and licence steps then did the same to a `-Whisper` build's environment between the check that
# passed and the build that followed it. A step that changes the thing it is measuring has stopped
# measuring it, and this script's own contract is that it installs nothing and writes nothing
# outside `dist\`.
#
# What `--no-sync` costs is that a stale environment is not repaired here. That is deliberate: the
# repair is `uv sync`, which sits behind a network and a lockfile, and it belongs to whoever is
# making the release rather than to a script that says it touches nothing. What is missing is named,
# with the command that would install it.
#
# The project is named by an absolute path, and that is not decoration. Measured 2026-11-02:
# `uv run --no-sync --project backend` from a directory that holds no project of its own does not
# fail. It warns "`--no-sync` has no effect when used outside of a project" and runs an interpreter
# out of uv's own download cache — `cpython-3.12.11` on this machine, where this project's own
# environment is 3.13.14 and `pyproject.toml` pins `requires-python = ">=3.13,<3.14"`, so the
# interpreter it picked could not satisfy the project it was asked to run. A *relative*
# `--project` is that case whenever the caller's working directory
# is not the repository root, which is the ordinary way to invoke this script: `pwsh -File
# D:\...\scripts\package.ps1` from wherever the shell happens to be. Every step below would then
# have asked a Python that has no PyInstaller, no `maximus` and no extras — and the one step that
# got past that would have frozen a sidecar out of the wrong interpreter and staged it as the
# release. The tool-server pre-flight below already names the project by absolute path; the helper
# now does the same, so the two cannot drift apart again.
function Invoke-Uv {
    [CmdletBinding()]
    param([Parameter(ValueFromRemainingArguments = $true)][object[]]$Arguments)
    & uv run --no-sync --project (Join-Path $root 'backend') @Arguments
}

# A native command with its two output streams kept apart, returning Out / Err / Exit.
#
# `2>&1` is what this exists to avoid. It folds stderr into the same value as stdout, and a native
# command's stderr arrives as ErrorRecord objects: a chunk the console codepage cannot decode
# stringifies to `System.Management.Automation.RemoteException`, with the tool's own text running on
# behind it. Measured on the 2026-11-02 build — `@playwright/cli` printed an "Update available for
# @playwright/cli: 0.1.22 → 0.1.23" box to stderr, and the joined value, box-drawing characters and a
# second version number and all, is what the bundle's readme.txt would have shipped. The ASCII check
# at step 4d stopped that build ten minutes into itself; the check is the only reason it did.
#
# The exit code is the gate every call site here actually cares about. stderr comes back apart so a
# tool's own warning can be printed without being pasted into a value that a shipped file then quotes.
function Invoke-StdoutOnly {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [Parameter(ValueFromRemainingArguments = $true)][object[]]$Arguments
    )
    $errPath = Join-Path ([IO.Path]::GetTempPath()) ('maximus-stderr-' + [guid]::NewGuid() + '.txt')
    $out = @(& $Exe @Arguments 2>$errPath)
    $exit = $LASTEXITCODE
    # The explicit `if` rather than a cast: `Get-Content -Raw` on a zero-byte file emits nothing, and
    # an assignment from an expression that emits nothing assigns `$null` whatever cast stands in
    # front of it — measured on this machine, 2026-11-02. Silence on stderr is the usual case, so that
    # `$null` is what this line meets most often.
    $errRaw = if (Test-Path -LiteralPath $errPath) { Get-Content -LiteralPath $errPath -Raw } else { $null }
    $err = if ($errRaw) { [string]$errRaw } else { '' }
    Remove-Item -LiteralPath $errPath -Force -ErrorAction SilentlyContinue
    @{ Out = $out; Err = $err; Exit = $exit }
}

# The environment has to exist for any of the above to answer anything.
$backendVenv = Join-Path $root 'backend\.venv'
if (-not (Test-Path -LiteralPath (Join-Path $backendVenv 'Scripts\python.exe'))) {
    Write-Error "no backend environment at $backendVenv - this script builds from an environment and does not create one (``uv sync --extra whisper --extra piper --group build`` in backend\)"
    exit 1
}

# ------------------------- 0. the two trees this build overwrites, and whoever is holding them
# This script deletes and rewrites both of them: the sidecar directory PyInstaller collects into, and
# the staged bundle. A process whose own image lives inside either one keeps its DLLs mapped, so the
# wipe fails on the first DLL it reaches — measured twice on this machine, once ~9 minutes into a
# build, when the person's own dev window was still running and its `windows-mcp` row had been
# hand-pointed at a staged bundle's interpreter (`<dist>\tools\mcp\python\python.exe -m windows_mcp
# serve`, the row that dodges a 40 s `uvx` cold start). The failure is real but it is not a packaging
# defect, and discovering it after PyInstaller, the notices and a cargo release wastes the whole run.
# So the question is asked before anything is built, and answered with the process id and the command
# line: that is exactly what a person needs in order to close the right thing.
Step 'the trees this build overwrites, and nobody holding them'
foreach ($tree in @($stage, (Join-Path $dist 'sidecar-dir'))) {
    if (-not (Test-Path -LiteralPath $tree)) { continue }
    $prefix = $tree.TrimEnd('\') + '\'
    $holders = @(Get-CimInstance Win32_Process | Where-Object {
        $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)
    })
    if (-not $holders) {
        Write-Host "  ok    $tree  [no running process started from it]"
        continue
    }
    foreach ($h in $holders) { Write-Host ("        pid {0}  {1}" -f $h.ProcessId, $h.CommandLine) }
    Write-Error (
        'a running process holds files inside {0}: {1} process(es) named above were started from that ' +
        'tree, so its DLLs are mapped and the wipe below would fail. Close them — a dev window whose ' +
        'MCP row points into a staged bundle keeps one alive — and run this build again.' -f $tree,
        $holders.Count
    )
    exit 1
}

# ------------------------------------------------------------- 0a. the version this build names
# Five files carry the release's version, and the numbers a person can put side by side come from
# different ones of them: the readme header reads `tauri.conf.json`, the About panel reads all four
# manifests *plus* `maximus.__version__`, and the handshake the sidecar sends the shell carries
# `__version__`. `backend\tests\test_about.py::test_every_manifest_in_this_checkout_is_read` pins
# that they agree — and a release build never runs that test. So the one property this script could
# break without noticing is checked here, of the panel's own reader rather than by parsing five
# files in PowerShell: a second reader would be a sixth copy of the number, which is the very thing
# being guarded. A bundle whose readme names one version while its backend answers another is a
# bundle someone has to stop trusting, and a half-bumped tree is how a release note ends up
# describing a build that was never made.
Step 'version: the five stamps this build carries, before anything is built'
Push-Location -LiteralPath $root
try {
    # One line, and passed as a splatted array. Both halves are measured rather than stylistic: a
    # multi-line string is one more thing a native command line has to carry, and `Invoke-Uv python -I
    # -c ...` never reaches `uv` at all — `-I` is parsed as a parameter of the wrapper function, where
    # it is ambiguous between `-InformationAction` and `-InformationVariable`, and the step died with
    # "Parameter cannot be processed because the parameter name 'I' is ambiguous" before anything was
    # built. An array makes every element one literal argument. Single quotes throughout the Python for
    # the same reason: every double quote in it is one more thing the shell has to get right.
    $versionScript = "from maximus import __version__, about; " +
        "print('maximus/__init__.py=' + __version__); " +
        "[print(r['name'] + '=' + (r['version'] or r['problem'])) for r in about.manifests(about.roots())]"
    $versionLines = @(Invoke-Uv @('python', '-I', '-c', $versionScript))
    if ($LASTEXITCODE -ne 0 -or @($versionLines).Count -lt 5) {
        Write-Error "could not read the version stamps (exit $LASTEXITCODE): $($versionLines -join ' ')"
        exit 1
    }
    $stamps = [ordered]@{}
    foreach ($line in $versionLines) {
        $split = $line.IndexOf('=')
        if ($split -gt 0) { $stamps[$line.Substring(0, $split)] = $line.Substring($split + 1) }
    }
    $agreed = @($stamps.Values | Select-Object -Unique)
    if ($agreed.Count -ne 1) {
        $named = ($stamps.GetEnumerator() | ForEach-Object { "$($_.Key) $($_.Value)" }) -join ', '
        # Same shape as the note in the piper pre-flight below: `-f` after a `+` formats only the
        # fragment on its right, so this line would have printed `the version stamps disagree: {0}`
        # — the one number the builder needs. Found by the sweep that turned up the piper message,
        # not by a run: this branch has never fired, because the five stamps have agreed on every
        # build ever made.
        Write-Error (('the version stamps disagree: {0} — one release carries one version, and the ' +
            'About panel is where a person would find out otherwise') -f $named)
        exit 1
    }
    # Carried out of this step for the two places downstream that would otherwise re-read a stamp
    # and fall back to a word instead of failing: the `build-info.json` written beside the staged
    # sidecar (so `make-installer.ps1` can cross-check the payload against the label it is about
    # to write) and the readme header. A step that proves the stamps agree and then throws the
    # answer away makes every later reader guess again.
    $script:agreedVersion = $agreed[0]
    Write-Host ("  ok    {0} stamps agree on {1}" -f $stamps.Count, $agreed[0]) -ForegroundColor DarkGreen
}
finally { Pop-Location }

# Sizes for a file that ships, as opposed to sizes printed on this console. `{0:N0}` under this
# machine's culture separates the groups with a non-breaking space, and `readme.txt` is read on a
# machine whose codepage this build cannot know — so the shipped text gets ASCII digits and ASCII
# commas, whatever the machine that built it prefers.
function Format-Plain([long]$bytes) {
    [string]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:N0}', $bytes)
}

# The same rule for a size written in megabytes. One line of the readme header had been formatting
# its MB figure with the machine's own culture instead of calling the helper above, and that stayed
# invisible for every build this script has ever made, because none of them crossed 1000 MB and a
# number under 1000 has no group separator to get wrong. The first one that did printed
# `1 010,8 MB` with U+00A0 in it, and the script's own ASCII gate failed the build for it — at the
# last step, after the sidecar, the notices, the web bundle and the shell were all already built.
# Staging two neural voices is what crossed the line.
function Format-PlainMb([double]$megabytes) {
    [string]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:N1}', $megabytes)
}

# -------------------------------------------------------------------- 0. ffmpeg, first of all
# Checked before anything is built, like the two checks after it: the expensive failure is a
# three-minute PyInstaller run that ends in "the bundle has no ffmpeg". This script copies and never
# fetches, so all it can do about a machine that has not run scripts\fetch-ffmpeg.ps1 is name it.
#
# The pinned tag, the pinned sha256 and the pinned banner live in that script and are not repeated
# here. A second copy of the number is a second number that can go stale, and the two would then
# disagree in silence. What this step can honestly check is three things: that the directory exists,
# that the licence text and the provenance note came with it, and that the exe actually starts.
$ffmpegSourceDir = Join-Path $dist '.tools\ffmpeg'
if ($Ffmpeg) {
    Step "ffmpeg: the copy this bundle will carry, before anything is built"
    $ffmpegSourceExe = Join-Path $ffmpegSourceDir 'ffmpeg.exe'
    if (-not (Test-Path -LiteralPath $ffmpegSourceExe)) {
        Write-Error ("no ffmpeg at $ffmpegSourceExe — run ``scripts\fetch-ffmpeg.ps1`` first. This script copies that " +
            'directory into tools\ffmpeg and does not download one; -NoFfmpeg builds a bundle that needs an ffmpeg ' +
            'on the machine it ships to')
        exit 1
    }
    # The two files are the obligation, not a courtesy: the copy is an LGPL build, and a recipient
    # handed the exe and seven DLLs with no licence text and no pointer to the source was handed an
    # incomplete conveyance. Named here so the failure is "LICENSE.txt is missing" rather than a
    # shipped bundle nobody can check.
    $ffmpegDocs = @('LICENSE.txt', 'PROVENANCE.txt') | Where-Object {
        -not (Test-Path -LiteralPath (Join-Path $ffmpegSourceDir $_))
    }
    if ($ffmpegDocs) {
        Write-Error (("dist\.tools\ffmpeg has no {0} — re-run ``scripts\fetch-ffmpeg.ps1 -Force``; an LGPL build " +
            'cannot travel without its licence text and a pointer to the source') -f ($ffmpegDocs -join ', '))
        exit 1
    }
    # Run it, and keep the line it printed. The readme header and the size report quote the version
    # the *staged copy* answered, which is the same rule step 4c follows for the node tools; and the
    # staged copy in the bundle is then checked against this line, which is what catches a
    # dist\.tools\ffmpeg that was filled from a different build than this one.
    $ffmpegRun = Invoke-StdoutOnly -Exe $ffmpegSourceExe '-hide_banner' '-version'
    $ffmpegBanner = @(@($ffmpegRun.Out) | Where-Object { $_ -like 'ffmpeg version*' } | Select-Object -First 1)
    if ($ffmpegRun.Exit -ne 0 -or $ffmpegBanner.Count -eq 0) {
        Write-Host '  FAIL  the ffmpeg in dist\.tools\ffmpeg would not run on this machine' -ForegroundColor Red
        Write-Host ((@($ffmpegRun.Out) -join "`n") + "`n" + $ffmpegRun.Err)
        exit 1
    }
    $ffmpegBanner = [string]$ffmpegBanner[0]
    # Same guard the tool versions get below: this string goes into readme.txt, and readme.txt has to
    # be readable on a codepage this build cannot know.
    if ($ffmpegBanner -match '[^\x20-\x7E]') {
        Write-Host ("  FAIL  the staged ffmpeg printed a version that cannot go into an ASCII file: [{0}]" -f
            ($ffmpegBanner -replace '[^\x20-\x7E]', '?')) -ForegroundColor Red
        exit 1
    }
    $ffmpegVersion = (@($ffmpegBanner -split '\s+'))[1]
    $ffmpegSourceBytes = (Get-ChildItem -LiteralPath $ffmpegSourceDir -Recurse -File | Measure-Object Length -Sum).Sum
    $ffmpegSourceFiles = @(Get-ChildItem -LiteralPath $ffmpegSourceDir -Recurse -File).Count
    Write-Host "  ok    $ffmpegBanner" -ForegroundColor DarkGreen
    Write-Host ("  ok    {0} files  [{1:N0} bytes] in $ffmpegSourceDir" -f `
        $ffmpegSourceFiles, [double]$ffmpegSourceBytes) -ForegroundColor DarkGreen
}

# ----------------------------------------------------------------------- 0. uv, every build
# Checked before anything is built, for the ffmpeg reason one step earlier: this script copies
# and never fetches, so all it can do about a machine that has not run scripts\fetch-uv.ps1 is
# name it. Behind no switch, unlike ffmpeg: uv joins node.exe as a binary every build carries,
# because the tool panel offers uv-type bundle installs on every build and the refusal when there
# is no uv is a sentence inside the panel rather than a build choice.
#
# The pinned tag, sha256 and banner live in scripts\fetch-uv.ps1 and are not repeated here — the
# fetch-ffmpeg.ps1 rule that a second copy of the number is a second number that can go stale.
# What this step can honestly check is three things: that the directory exists, that the two
# licence texts and the provenance note came with it, and that the exe actually starts.
$uvSourceDir = Join-Path $dist '.tools\uv'
Step "uv: the copy this bundle will carry, before anything is built"
$uvSourceExe = Join-Path $uvSourceDir 'uv.exe'
if (-not (Test-Path -LiteralPath $uvSourceExe)) {
    Write-Error ("no uv at $uvSourceExe — run ``scripts\fetch-uv.ps1`` first. This script copies that " +
        'directory into tools\uv and does not download one; without it the bundle installs ' +
        'uv-type tool-server bundles only on a machine that already has a uv of its own')
    exit 1
}
# The three documents are the obligation, not a courtesy: unlike ffmpeg's archive, uv's release
# zip carries no licence text at all, so the fetched texts and the provenance note *are* the
# whole conveyance travelling beside the exe. Named here so the failure is "LICENSE-APACHE is
# missing" rather than a shipped bundle nobody can check.
$uvDocs = @('LICENSE-APACHE', 'LICENSE-MIT', 'PROVENANCE.txt') | Where-Object {
    -not (Test-Path -LiteralPath (Join-Path $uvSourceDir $_))
}
if ($uvDocs) {
    Write-Error (("dist\.tools\uv has no {0} — re-run ``scripts\fetch-uv.ps1 -Force``; the release zip carries " +
        'no licence text, so without these files the bundle cannot be checked or re-licensed downstream') -f
        ($uvDocs -join ', '))
    exit 1
}
# Run it, and keep the line it printed, in ffmpeg's idiom exactly: `Invoke-StdoutOnly` so only
# stdout becomes a value, `@(...)` and the `[string]` cast because a native command's one line of
# output still arrives as a System.Object[], and the readme header and the size report quote the
# version the *staged copy* answered. The staged copy in the bundle is then checked against this
# line, which is what catches a dist\.tools\uv that was filled from a different build.
$uvRun = Invoke-StdoutOnly -Exe $uvSourceExe '--version'
$uvBanner = @(@($uvRun.Out) | Where-Object { $_ -like 'uv *' } | Select-Object -First 1)
if ($uvRun.Exit -ne 0 -or $uvBanner.Count -eq 0) {
    Write-Host '  FAIL  the uv in dist\.tools\uv would not run on this machine' -ForegroundColor Red
    Write-Host ((@($uvRun.Out) -join "`n") + "`n" + $uvRun.Err)
    exit 1
}
$uvBanner = [string]$uvBanner[0]
# Same guard the ffmpeg banner gets above: the version read out of this line goes into the
# generated readme, and readme.txt has to be readable on a codepage this build cannot know.
if ($uvBanner -match '[^\x20-\x7E]') {
    Write-Host ("  FAIL  the staged uv printed a version that cannot go into an ASCII file: [{0}]" -f
        ($uvBanner -replace '[^\x20-\x7E]', '?')) -ForegroundColor Red
    exit 1
}
$uvVersion = (@($uvBanner -split '\s+'))[1]
$uvSourceBytes = (Get-ChildItem -LiteralPath $uvSourceDir -Recurse -File | Measure-Object Length -Sum).Sum
$uvSourceFiles = @(Get-ChildItem -LiteralPath $uvSourceDir -Recurse -File).Count
Write-Host "  ok    $uvBanner" -ForegroundColor DarkGreen
Write-Host ("  ok    {0} files  [{1:N0} bytes] in $uvSourceDir" -f `
    $uvSourceFiles, [double]$uvSourceBytes) -ForegroundColor DarkGreen

# ------------------------------------- 0. the bundle this build ships inside itself, checked first
# Same position and the same reason as uv: this script copies and never fetches, so all it can do
# about a machine that has not run scripts\fetch-corresync.ps1 is name it. Behind no switch, like
# uv: `maximus\mcp\bundles.py::SHIPPED_BUNDLES` names this archive on every build, and a build
# without it silently seeds no corresync row — a classification table with no server to classify.
#
# The tag, the digest and the byte count live in scripts\fetch-corresync.ps1 and are not repeated
# here (the fetch-uv.ps1 rule that a second copy of the number is a second number that can go
# stale), and unlike uv nothing here is *run*: the archive carries somebody else's 80 MB binary,
# and there is no `--version` for it that would not mean executing it. The fetcher read the
# archive instead — manifest, launcher idiom, licence members — and the product re-checks the
# digest itself at first unpack. What this step can honestly check is that the two staged files
# are there, that exactly one archive is among them, and that it carries the exact name both the
# artefact list below and the Python pin look for, so the three agree loudly when a pin moves.
$corSourceDir = Join-Path $dist '.tools\mcp_bundles'
Step "corresync: the copy this bundle will carry, before anything is built"
if (-not (Test-Path -LiteralPath $corSourceDir)) {
    Write-Error ("no bundle directory at $corSourceDir — run ``scripts\fetch-corresync.ps1`` first. " +
        'This script copies it into tools\mcp_bundles and does not download one; without it the ' +
        'first start unpacks nothing, seeds no corresync row, and the classification this build ' +
        'ships has no server to classify')
    exit 1
}
if (-not (Test-Path -LiteralPath (Join-Path $corSourceDir 'PROVENANCE.txt'))) {
    Write-Error ('dist\.tools\mcp_bundles has no PROVENANCE.txt — re-run ``scripts\fetch-corresync.ps1 -Force``; ' +
        'an unsigned third-party binary shipped by default with no note naming where its bytes came ' +
        'from is a build nobody can audit')
    exit 1
}
$corArchives = @(Get-ChildItem -LiteralPath $corSourceDir -Filter '*.mcpb' -File)
if ($corArchives.Count -ne 1) {
    Write-Error (("dist\.tools\mcp_bundles holds {0} .mcpb archives; exactly one is expected — re-run " +
        '``scripts\fetch-corresync.ps1 -Force``') -f $corArchives.Count)
    exit 1
}
if ($corArchives[0].Name -ne 'corresync_0.9.4.mcpb') {
    Write-Error (("dist\.tools\mcp_bundles holds $($corArchives[0].Name), but the artefact list below and " +
        'maximus\mcp\bundles.py both name corresync_0.9.4.mcpb — the pin moved; update the artefact ' +
        'list here and the SHIPPED_BUNDLES entry in the backend deliberately, together'))
    exit 1
}
$corSourceBytes = (Get-ChildItem -LiteralPath $corSourceDir -Recurse -File | Measure-Object Length -Sum).Sum
$corSourceFiles = @(Get-ChildItem -LiteralPath $corSourceDir -Recurse -File).Count
Write-Host ("  ok    {0} + PROVENANCE.txt, the name the backend pins" -f $corArchives[0].Name) -ForegroundColor DarkGreen
Write-Host ("  ok    {0} files  [{1:N0} bytes] in $corSourceDir (read, never run, by the fetcher)" -f `
    $corSourceFiles, [double]$corSourceBytes) -ForegroundColor DarkGreen

# ----------------------------------------------------------------- 0. whisper, checked first
# Checked before anything is built, because the expensive failure is a three-minute PyInstaller
# run that ends in "the extra was not in the environment". This script installs nothing and
# downloads nothing: it names the command that would fix each of the two cases instead.
if ($Whisper) {
    Step "whisper: the extra and the weights for '$WhisperModel', before anything is built"
    $missing = (Invoke-Uv python -c "import importlib.util as u; print(','.join(n for n in ('faster_whisper','ctranslate2','onnxruntime','av','numpy') if u.find_spec(n) is None))") -join ''
    if ($LASTEXITCODE -ne 0) {
        Write-Error "could not inspect the build environment (exit $LASTEXITCODE)"
        exit 1
    }
    if ($missing) {
        Write-Error "the build environment has no $missing — run ``uv sync --extra whisper`` in backend\ first"
        exit 1
    }
    Write-Host '  ok    faster_whisper, ctranslate2, onnxruntime, av, numpy are importable' -ForegroundColor DarkGreen

    $snapshots = Join-Path $modelCache "$modelRepo\snapshots"
    $weights = if (Test-Path -LiteralPath $snapshots) {
        @(Get-ChildItem -LiteralPath $snapshots -Directory | Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'model.bin') })
    }
    else { @() }
    if (-not $weights) {
        Write-Error "no weights for '$WhisperModel' under $modelCache — run ``uv run --project backend python scripts\fetch-asr-model.py $WhisperModel``"
        exit 1
    }
    $modelBytes = (Get-ChildItem -LiteralPath (Join-Path $modelCache $modelRepo) -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    Write-Host ("  ok    {0}  [{1:N0} bytes] in {2}" -f $modelRepo, [double]$modelBytes, $modelCache) -ForegroundColor DarkGreen
    $env:MAXIMUS_WHISPER = '1'
}

# ------------------------------------------------------------------- 0. piper, checked next
# The same rule as the recogniser, for the same reason: the expensive failure is a three-minute
# PyInstaller run that ends in "the extra was not in the environment", and this script installs
# nothing and downloads nothing — it names the command that would fix each case instead.
if ($Piper) {
    Step 'piper: the extra and the voices, before anything is built'
    $ttsMissing = (Invoke-Uv python -c "import importlib.util as u; print(','.join(n for n in ('piper','onnxruntime','numpy') if u.find_spec(n) is None))") -join ''
    if ($LASTEXITCODE -ne 0) {
        Write-Error "could not inspect the build environment (exit $LASTEXITCODE)"
        exit 1
    }
    if ($ttsMissing) {
        Write-Error "the build environment has no $ttsMissing — run ``uv sync --extra piper`` in backend\ first"
        exit 1
    }
    Write-Host '  ok    piper, onnxruntime, numpy are importable' -ForegroundColor DarkGreen

    # The pair comes from the product rather than from a list typed here, for the reason every other
    # list in this script is computed rather than written: a voice the product stops shipping and a
    # packaging step keeps staging is 63 MB of dead weight in a bundle that travels, and the settings
    # panel would be offering a voice the folder does not have.
    $voiceNames = @((Invoke-Uv python -c "from maximus.voice.tts_piper import DEFAULT_VOICES as v; print(','.join(v))") -join '' -split ',')
    if ($LASTEXITCODE -ne 0 -or -not $voiceNames -or -not $voiceNames[0]) {
        Write-Error "could not read the voices the product names (exit $LASTEXITCODE)"
        exit 1
    }
    # Both halves of every voice, or the build stops. A `.onnx` beside no `.onnx.json` is exactly the
    # case a directory listing waves through: the weights are there, the loader cannot read the
    # sample rate or the phoneme id map, and the bundle ships a voice that says nothing.
    $missingVoices = @($voiceNames | Where-Object {
        -not (Test-Path -LiteralPath (Join-Path $voiceCache ('{0}.onnx' -f $_))) -or
        -not (Test-Path -LiteralPath (Join-Path $voiceCache ('{0}.onnx.json' -f $_)))
    })
    if ($missingVoices) {
        # Parenthesised as one string before `-f`: the operator binds to the right-hand operand of
        # `+`, so a split format string that is not wrapped formats only its last fragment — every
        # placeholder in the first half would have reached the terminal as `{0}` and `{1}`, in a
        # message whose whole job is to tell someone what to run.
        Write-Error (('no voice files for {0} under {1} — run ``uv run --project backend python ' +
            'scripts\fetch-piper-voices.py``') -f ($missingVoices -join ', '), $voiceCache)
        exit 1
    }
    $voiceBytes = [long]0
    foreach ($voice in $voiceNames) {
        foreach ($ext in @('.onnx', '.onnx.json')) {
            $voiceBytes += (Get-Item -LiteralPath (Join-Path $voiceCache "$voice$ext")).Length
        }
    }
    Write-Host ("  ok    {0} voice(s)  [{1:N0} bytes] in {2}" -f `
        $voiceNames.Count, [double]$voiceBytes, $voiceCache) -ForegroundColor DarkGreen
    $env:MAXIMUS_PIPER = '1'
}

# --------------------------------------------------------------------- 0. rag, checked next
# The same rule as the recogniser and the voices — the expensive failure is a three-minute
# PyInstaller run that ends in "the extra was not in the environment" — with one thing those two do
# not have: this payload is a Hugging Face *cache*, whose layout has to survive the trip into an
# installer. So the weights are checked with the product's own question (`weights_present`) rather
# than a directory listing written here: a cache that "exists" can be an interrupted download with
# no ONNX graph anywhere in it, and the difference is the whole failure. This script installs
# nothing and downloads nothing; it names the command that would fix each case instead.
if ($Rag) {
    Step 'rag: the extra and the embedder weights, before anything is built'
    $ragMissing = (Invoke-Uv python -c "import importlib.util as u; print(','.join(n for n in ('fastembed','pypdf','huggingface_hub','onnxruntime','numpy') if u.find_spec(n) is None))") -join ''
    if ($LASTEXITCODE -ne 0) {
        Write-Error "could not inspect the build environment (exit $LASTEXITCODE)"
        exit 1
    }
    if ($ragMissing) {
        Write-Error "the build environment has no $ragMissing — run ``uv sync --extra rag`` in backend\ first"
        exit 1
    }
    Write-Host '  ok    fastembed, pypdf, huggingface_hub, onnxruntime, numpy are importable' -ForegroundColor DarkGreen

    # The embedder is read from the product, not typed here: the weights that travel have to be the
    # ones the shipped `Embedder` Literal names, and the cache folder is named for the Hugging Face
    # repository rather than for that registry key (the `-Q` entry caches under the unquantized
    # spelling), so a hand-written folder name here would look in a directory that cannot exist.
    $ragModel = (Invoke-Uv python -c "from maximus.config import load_config; from maximus.rag import EMBEDDER_MODELS as m; print(m[load_config().rag.embed_model])") -join ''
    if ($LASTEXITCODE -ne 0 -or -not $ragModel) {
        Write-Error "could not read the embedder the product names (exit $LASTEXITCODE)"
        exit 1
    }
    $ragProbe = 'import sys; from pathlib import Path; from maximus.rag import weights_present; ' +
        'print(int(weights_present(Path(sys.argv[1]), sys.argv[2])))'
    $ragHas = (Invoke-Uv python -c $ragProbe $ragCache $ragModel) -join ''
    if ($LASTEXITCODE -ne 0) {
        Write-Error "could not inspect $ragCache (exit $LASTEXITCODE)"
        exit 1
    }
    if ($ragHas -ne '1') {
        Write-Error (("no usable weights for {0} under {1} — run ``uv run --project backend python " +
            'scripts\fetch-embedder-model.py``, then build again (or -NoRag to ship without them)') -f `
            $ragModel, $ragCache)
        exit 1
    }
    $ragBytes = (Get-ChildItem -LiteralPath $ragCache -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    Write-Host ("  ok    {0}  [{1:N0} bytes of cache] in {2}" -f `
        $ragModel, [double]$ragBytes, $ragCache) -ForegroundColor DarkGreen
    $env:MAXIMUS_RAG = '1'
}

# ------------------------------------------------------------- 0b. the browser tooling
# Resolved here, staged later, for the same reason the whisper check is here: the expensive
# failure is a three-minute build that ends in "the package was not in node_modules".
#
# The set is computed from the installed manifests rather than typed into this script. A list
# written by hand is a list that goes wrong the day one of these packages gains a dependency,
# and a bundle missing a transitive package fails at the first tool call rather than at build
# time. Walking `dependencies` from what `package.json` declares is the same closure the
# application's own licence report walks, for the same reason.
# One variable answers "does this bundle carry the Playwright tooling", and everything downstream
# that describes the bundle reads it. It is not `$Browser`: `-BrowserCache` on its own also walks the
# closure (line below) and copies those packages into `tools\`, so a build that asked only for a
# staged browser was shipping the tooling while the readme, the wrappers and the artefact list all
# said it was not there. The bytes decide the sentence, not the flag that led to them.
$browserTier = [bool]($Browser -or $BrowserCache)
$browserPackages = @()
$browserNode = ''
if ($browserTier) {
    Step 'browser: the packages and the runtime this bundle will carry, before anything is built'
    $npmRoot = Join-Path $root 'node_modules'
    $rootManifest = Join-Path $root 'package.json'
    if (-not (Test-Path -LiteralPath $rootManifest)) {
        Write-Error "no $rootManifest — this script copies the browser tooling from this repository's node_modules and installs nothing"
        exit 1
    }
    $declared = Get-Content -LiteralPath $rootManifest -Raw | ConvertFrom-Json

    $queue = [System.Collections.Generic.Queue[string]]::new()
    foreach ($property in $declared.devDependencies.PSObject.Properties) { $queue.Enqueue($property.Name) }
    $seen = [System.Collections.Generic.HashSet[string]]::new()
    $absent = @()
    while ($queue.Count -gt 0) {
        $name = $queue.Dequeue()
        if (-not $seen.Add($name)) { continue }
        $dir = Join-Path $npmRoot ($name -replace '/', '\')
        $manifest = Join-Path $dir 'package.json'
        if (-not (Test-Path -LiteralPath $manifest)) { $absent += $name; continue }
        $data = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
        $browserPackages += [pscustomobject]@{
            Name = $name
            Version = [string]$data.version
            Dir = $dir
            Bytes = (Get-ChildItem -LiteralPath $dir -Recurse -File | Measure-Object Length -Sum).Sum
        }
        if ($data.dependencies) {
            foreach ($property in $data.dependencies.PSObject.Properties) { $queue.Enqueue($property.Name) }
        }
    }
    if ($absent) {
        Write-Error ("these packages are declared but not installed: {0} — run ``npm install`` in the repository root first; this script does not" -f ($absent -join ', '))
        exit 1
    }
    # The declared pin and the installed version have to agree, because the pin in
    # `[mcp].pins` and the tool list in the permission table are both written against a number.
    foreach ($package in $browserPackages) {
        $asked = $declared.devDependencies.($package.Name)
        if ($asked -and $asked -ne $package.Version) {
            Write-Error "$($package.Name) is declared as $asked and installed as $($package.Version) — the bundle would ship a version no configuration was written against"
            exit 1
        }
    }
    foreach ($package in $browserPackages) {
        Write-Host ("  ok    {0} {1}  [{2:N0} bytes]" -f $package.Name, $package.Version, [double]$package.Bytes) -ForegroundColor DarkGreen
    }

    if ($Browser) {
        $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
        if (-not $nodeCommand) {
            Write-Error 'no node on PATH — a -Browser bundle carries its own node.exe, so one has to be copied from somewhere'
            exit 1
        }
        $browserNode = $nodeCommand.Source
        # The same runtime the skill fetcher needs, remembered so 0d does not go looking twice and
        # print the same line twice. One node.exe is staged per bundle, whichever tools use it.
        $script:nodeExe = $browserNode
        # Run, not just found. A bundle that stages this exe is claiming a node that *works* on a
        # machine with no Node.js installed, and a half-copied or quarantined exe answers nothing —
        # every probe downstream (portable start, the skill fetcher) would then be the first place
        # anyone learns the staged copy does not run.
        $nodeVersion = (& $browserNode --version) -join ''
        $nodeExit = $LASTEXITCODE
        if ($nodeExit -ne 0 -or -not $nodeVersion) {
            Write-Error "the node on PATH ($browserNode) exited $nodeExit answering --version — a -Browser bundle stages this exact exe as the bundle's own node.exe; a copy of a binary that does not run is what a broken machine ships"
            exit 1
        }
        Write-Host ("  ok    {0}  {1}  [{2:N0} bytes]" -f $browserNode, $nodeVersion, (Get-Item -LiteralPath $browserNode).Length) -ForegroundColor DarkGreen
    }

    if ($BrowserCache) {
        $cacheRoot = if ($env:PLAYWRIGHT_BROWSERS_PATH) { $env:PLAYWRIGHT_BROWSERS_PATH }
        else { Join-Path $env:LOCALAPPDATA 'ms-playwright' }
        $builds = @(Get-ChildItem -LiteralPath $cacheRoot -Directory -Filter 'chromium-*' -ErrorAction SilentlyContinue |
            Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'chrome-win64\chrome.exe') } |
            Sort-Object { [int]($_.Name -replace 'chromium-', '') } -Descending)
        if (-not $builds) {
            Write-Error "no chromium build with a chrome.exe under $cacheRoot — this script copies a browser, it does not download one (``npx playwright install chromium``)"
            exit 1
        }
        $script:browserCacheRoot = $cacheRoot
        $script:browserCacheDir = $builds[0].Name
        $cacheBytes = (Get-ChildItem -LiteralPath $builds[0].FullName -Recurse -File | Measure-Object Length -Sum).Sum
        Write-Host ("  ok    {0}\{1}  [{2:N0} bytes]" -f $cacheRoot, $builds[0].Name, [double]$cacheBytes) -ForegroundColor DarkGreen
    }
}

# The hashes of the two generated files that live *in the tree* rather than under `dist\`, taken
# before either generator runs. `scripts\help-site.py` writes `help\settings.html` — the committed
# page the help route and `backend\tests\test_help_site.py` both read — and
# `scripts\license-report.py` writes `LICENSES.md` at the repository root even when it was called
# only for `--notices`. `help\settings.html` is idempotent, so a current tree sees no change; a
# drifted one gets rewritten, and section 2a below is what notices and says so — and LICENSES.md is
# idempotent in everything except its own timestamp, which is why the comparison below is not a
# straight file hash. Without that snapshot the
# byte-for-byte claim in the help step is self-fulfilling: the build repairs the very drift the
# test suite exists to catch, the release passes, and the repository keeps a stale file nobody was
# told about.
#
# The comparison is not a whole-file hash, because one of these two files is not idempotent in bytes.
# LICENSES.md carries the minute it was generated — `"generated_at": "2026-11-02T08:27:52+01:00"` — so
# every build rewrites it and every build reported "this build rewrote LICENSES.md". Measured
# 2026-11-02: the second build of the day raised that warning over a file the first build of the day
# had already corrected, and the only difference between them was the stamp. A warning that fires on
# every run is a warning nobody reads, and the drift it would have flagged — `tzdata` arriving in the
# venv with no row in the committed notices — had already passed the whole test suite unseen that same
# morning. The stamp is the one line that is a fact about the run rather than about the machine, so it
# is the one line dropped before hashing.
function Get-DriftHash {
    [CmdletBinding()]
    param([Parameter(Mandatory = $true)][string]$Path)
    $text = Get-Content -LiteralPath $Path -Raw
    if ($null -eq $text) { $text = '' }
    $normalised = $text -replace '"generated_at":\s*"[^"]*"', '"generated_at":"*"'
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($normalised)
    (([System.Security.Cryptography.SHA256]::Create().ComputeHash($bytes)) | ForEach-Object { $_.ToString('x2') }) -join ''
}
$script:treeDrift = @{}
foreach ($generated in @('help\settings.html', 'LICENSES.md')) {
    $path = Join-Path $root $generated
    if (Test-Path -LiteralPath $path) { $script:treeDrift[$generated] = Get-DriftHash -Path $path }
}

# ---------------------------------------------------------------- 0d. the skill fetcher
# Not behind a switch, unlike the browser tooling: the skills panel offers an index search on every
# build, and it offers it only on a machine where a fetcher was found at launch. A bundle that
# shipped without one would spend its whole life saying "no skill fetcher on this machine" — a
# sentence this script is in a position to prevent, so here it is a build failure rather than a
# runtime apology.
#
# The closure is computed the same way 0b computes the browser set: from the installed manifests,
# never from a list typed into this script. Measured on 2026-10-25, `skills@1.7.4` drags in seven
# transitive packages — 4.28 MB between them — and a bundle missing one of those would fail at the
# first search rather than here, which is the whole reason for walking it.
$skillPackages = @()
# `$script:nodeExe` is deliberately *not* cleared here. A `-Browser` build resolved the runtime in 0b,
# and one `node.exe` is staged per bundle whichever tools run on it; clearing it would resolve the same
# file a second time and print it as though it were a second finding.
Step 'skill fetcher: the package and the runtime every bundle carries'
$skillsNpmRoot = Join-Path $root 'node_modules'
$skillsManifest = Join-Path $root 'package.json'
if (-not (Test-Path -LiteralPath $skillsManifest)) {
    Write-Error "no $skillsManifest — this script copies the skill fetcher from this repository's node_modules and installs nothing"
    exit 1
}
$skillsDeclared = Get-Content -LiteralPath $skillsManifest -Raw | ConvertFrom-Json
if (-not $skillsDeclared.dependencies.skills) {
    Write-Error "package.json declares no dependencies.skills — the fetcher has to be pinned in the manifest before a build can carry it (``npm install --save-exact skills@<version>``)"
    exit 1
}

$skillQueue = [System.Collections.Generic.Queue[string]]::new()
$skillQueue.Enqueue('skills')
$skillSeen = [System.Collections.Generic.HashSet[string]]::new()
$skillAbsent = @()
while ($skillQueue.Count -gt 0) {
    $name = $skillQueue.Dequeue()
    if (-not $skillSeen.Add($name)) { continue }
    $dir = Join-Path $skillsNpmRoot ($name -replace '/', '\')
    $manifest = Join-Path $dir 'package.json'
    if (-not (Test-Path -LiteralPath $manifest)) { $skillAbsent += $name; continue }
    $data = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
    $skillPackages += [pscustomobject]@{
        Name = $name
        Version = [string]$data.version
        Dir = $dir
        Bytes = (Get-ChildItem -LiteralPath $dir -Recurse -File | Measure-Object Length -Sum).Sum
    }
    if ($data.dependencies) {
        foreach ($property in $data.dependencies.PSObject.Properties) { $skillQueue.Enqueue($property.Name) }
    }
}
if ($skillAbsent) {
    Write-Error ("the skill fetcher needs packages that are not installed: {0} — run ``npm install`` in the repository root first; this script does not" -f ($skillAbsent -join ', '))
    exit 1
}
# The pin in the manifest and the copy on disk have to be the same version, for the reason 0b gives
# about the browser packages: everything else in this repository — the licence report, the probe,
# the sentence the panel prints about its own fetcher — is written against a number.
foreach ($package in $skillPackages) {
    $asked = $skillsDeclared.dependencies.($package.Name)
    if ($asked -and $asked -ne $package.Version) {
        Write-Error "$($package.Name) is declared as $asked and installed as $($package.Version) — the bundle would ship a version no configuration was written against"
        exit 1
    }
}
foreach ($package in $skillPackages) {
    Write-Host ("  ok    {0} {1}  [{2:N0} bytes]" -f $package.Name, $package.Version, [double]$package.Bytes) -ForegroundColor DarkGreen
}

# The runtime, resolved here rather than assumed: the fetcher is a node program, and a portable
# bundle carries its own `node.exe` beside the packages so that it runs on a machine with no Node.js
# installed. `npm run build` at step 2b already needs node on this machine, so this asks for nothing
# the build did not already need.
if (-not $script:nodeExe) {
    $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
    if (-not $nodeCommand) {
        Write-Error 'no node on PATH — every bundle carries its own node.exe for the skill fetcher, so one has to be copied from somewhere'
        exit 1
    }
    $script:nodeExe = $nodeCommand.Source
    # The same run-not-found check the -Browser branch got: this exe is staged beside the skill
    # fetcher on every bundle, not just -Browser ones, and until now its version was printed from
    # inside the ok line where a non-zero exit had nowhere to be noticed.
    $nodeVersion = (& $script:nodeExe --version) -join ''
    $nodeExit = $LASTEXITCODE
    if ($nodeExit -ne 0 -or -not $nodeVersion) {
        Write-Error "the node on PATH ($script:nodeExe) exited $nodeExit answering --version — every bundle stages this exact exe beside the skill fetcher"
        exit 1
    }
    Write-Host ("  ok    {0}  {1}  [{2:N0} bytes]" -f $script:nodeExe, $nodeVersion, (Get-Item -LiteralPath $script:nodeExe).Length) -ForegroundColor DarkGreen
}
else {
    Write-Host ("  ok    {0}  — the same node.exe the browser tooling was resolved against" -f $script:nodeExe) -ForegroundColor DarkGreen
}

# ------------------------------------------------------- 0e. the tool-server environment, first
# Checked before the three-minute build for the same reason 0b and 0 are: the expensive failure is
# a build that ends in "the environment was not where you said it would be".
#
# Three numbers have to agree, and this is where two of the three meetings happen:
#
#   maximus\mcp\own.py            what the shipped row on the panel pins
#   backend\requirements-mcp.in   what the lock was resolved from (fetch-mcp-env.ps1 checked this
#                                 one against the first when it built the environment)
#   the staged .dist-info names   what the environment actually holds
#
# The third meeting is the one that matters at packaging time: an environment built last month
# against a pin that has since moved would stage 630 MB of a version this build refuses to run —
# `bundled.bundled_server()` falls back to the uvx line on a mismatch, so the bundle would carry
# the bytes and the rows would still need uv. Failing here is cheaper than shipping that.
$mcpEnvRoot = ''
$mcpEnvPackages = @()
if ($McpTools) {
    Step 'tool servers: the Python environment this bundle will carry, before anything is built'
    # (ADR-182 refused a `-McpTools` build with no `-BrowserCache` here, because the bundled search
    # row drove the staged environment's own `playwright` and that driver launches the chromium
    # build its own manifest names. ADR-183 retired the row and the driver with it, so the refusal
    # has nothing to refuse: an `-McpTools` environment now launches no browser at all.)
    $fetchedRoot = Join-Path $dist '.tools\mcp\python'
    # uv leaves a Windows junction under the version name it was *asked* for, pointing at the
    # directory holding the version it resolved: asking for 3.14 on 2026-10-26 produced
    # `cpython-3.14.3-windows-x86_64-none` and a link called `cpython-3.14-windows-x86_64-none`.
    # Counted as interpreters that is two, and copying out of the link rather than the tree makes
    # the bundle depend on a link uv created on another day. So: real directories only.
    $candidates = @(Get-ChildItem -LiteralPath $fetchedRoot -Directory -Force -ErrorAction SilentlyContinue |
        Where-Object { -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
                       (Test-Path -LiteralPath (Join-Path $_.FullName 'python.exe')) } |
        Sort-Object Name)
    if (-not $candidates) {
        Write-Error "no CPython under $fetchedRoot — this script copies the environment and installs nothing. Run ``pwsh -File scripts\fetch-mcp-env.ps1`` first (it is the only place a fetch happens), or build without -McpTools."
        exit 1
    }
    if ($candidates.Count -gt 1) {
        Write-Error "$fetchedRoot holds $($candidates.Count) interpreters ($($candidates.Name -join ', ')) — one bundle carries one environment; delete the one you did not build from."
        exit 1
    }
    $mcpEnvRoot = $candidates[0].FullName
    $mcpPython = Join-Path $mcpEnvRoot 'python.exe'

    # What the rows pin, read out of the backend's own code rather than retyped here. A number
    # written into this script would be a fourth thing to keep in step, and the last build that
    # had four copies of a version is the reason 0b walks a manifest instead of listing one.
    $declaredPins = & uv run --no-sync --project (Join-Path $root 'backend') python -I -c "from maximus.mcp.own import required_version as r; print(r('windows-mcp'))"
    if ($LASTEXITCODE -ne 0 -or @($declaredPins).Count -lt 1) {
        Write-Error 'could not read the pinned version out of maximus.mcp.own.required_version()'
        exit 1
    }
    # Index the wrapped array, never the capture itself: when a native command answers exactly ONE
    # line, PowerShell hands back a bare string, and `$declaredPins[0]` on a string is its first
    # CHARACTER — this banner answered `pins 0` for `0.8.8` on the first 0.4.1 build, 2026-11-14,
    # and it had never been seen because until ADR-183 this line printed TWO pins and the capture
    # was always an array. `@(...)` first, then index, then trim.
    $want = [ordered]@{ 'windows-mcp' = (@($declaredPins)[0] | Out-String).Trim() }

    $sitePackages = Join-Path $mcpEnvRoot 'Lib\site-packages'
    foreach ($package in $want.Keys) {
        $stem = $package -replace '-', '_'
        $found = @(Get-ChildItem -LiteralPath $sitePackages -Directory -Filter "$stem-*.dist-info" -ErrorAction SilentlyContinue | ForEach-Object Name)
        if ($found.Count -ne 1) {
            Write-Error "${package}: expected exactly one $stem-*.dist-info in $sitePackages, found $($found.Count) ($($found -join ', '))"
            exit 1
        }
        $have = ($found[0] -replace "^$stem-", '' -replace '\.dist-info$', '')
        if ($have -ne $want[$package]) {
            Write-Error "${package}: the environment at $mcpEnvRoot carries $have and maximus\mcp\own.py pins $($want[$package]) — rebuild it with scripts\fetch-mcp-env.ps1, or the rows will not use it"
            exit 1
        }
        $mcpEnvPackages += [pscustomobject]@{ Name = $package; Version = $have }
        Write-Host ("  ok    {0} {1}" -f $package, $have) -ForegroundColor DarkGreen
    }
    # The loop above proves the pinned rows EXIST in this environment; it says nothing about
    # everything else sitting in it. And this directory outlives its own build: package.ps1
    # copies it verbatim, fetches happen only in scripts\fetch-mcp-env.ps1, and the copy on this
    # machine was stamped 2026-10-26 — it rode every wrap since ADR-095 while the lock moved
    # underneath it. On 2026-11-14 (ADR-183) that became a correctness problem rather than a
    # smell: the row retired, the lock was regenerated 113 -> 91, and a wrap over the frozen
    # environment would have shipped all 22 removed packages — the whole transitive tree of the
    # retired search server, whisper and opencv included — inside the build that was supposed to
    # have removed it. Witnessed in order: the body below, run against the frozen environment,
    # answered `extra in env (22) … GUARD = REFUSE`; after scripts\fetch-mcp-env.ps1 -Force, the
    # same body answered 0 and 0, `GUARD = PASS`. So the copied environment is now required to BE
    # the lock, set for set, with one documented exception: `pip`, which uv's fetched standalone
    # CPython ships in its own site-packages while no lock names it (measured: it was the only
    # dist-info the 2026-10-26 environment held that its own lock could not account for).
    # PEP 503 normalisation both sides, because `jaraco.classes` is written with a dot in the
    # lock and lands as `jaraco_classes-…dist-info` — comparing raw strings makes one package
    # look both extra and missing, which is how a check starts lying. Version parts are stripped
    # from the dist-info name at the first dash before a digit; no version in this lock carries a
    # further dash (counted 2026-11-14: zero), and if one ever does the stem stops matching and
    # this refusal prints both sets loudly rather than guessing.
    $lockPath = Join-Path $root 'backend\requirements-mcp.txt'
    $lockNames = [System.Collections.Generic.HashSet[string]]::new()
    foreach ($line in Get-Content $lockPath) {
        if ($line -match '^([A-Za-z0-9][A-Za-z0-9._-]*)==') {
            [void]$lockNames.Add(($Matches[1].ToLowerInvariant() -replace '[-_.]+', '_'))
        }
    }
    $envNames = @(Get-ChildItem -LiteralPath $sitePackages -Directory -Filter '*.dist-info' |
        ForEach-Object { (($_.Name -replace '\.dist-info$', '' -replace '-[^-]*$', '').ToLowerInvariant() -replace '[-_.]+', '_') })
    $extraInEnv = @($envNames | Where-Object { $_ -ne 'pip' -and -not $lockNames.Contains($_) })
    $missingInEnv = @($lockNames | Where-Object { $envNames -notcontains $_ })
    if ($extraInEnv.Count -or $missingInEnv.Count) {
        Write-Error ("the environment at $mcpEnvRoot is not the lock $lockPath - extra in env: $(if ($extraInEnv) { $extraInEnv -join ', ' } else { 'none' }); missing in env: $(if ($missingInEnv) { $missingInEnv -join ', ' } else { 'none' }) — rebuild it with scripts\fetch-mcp-env.ps1 -Force before packaging, so the bundle carries exactly what the lock says")
        exit 1
    }
    Write-Host ("  ok    the environment is the lock: {0} dist-info dirs = {1} pins + pip" -f $envNames.Count, $lockNames.Count) -ForegroundColor DarkGreen
    # The interpreter runs, from the directory it will be copied out of, with nothing from this
    # repository on its import path: -I is what keeps a planted module in the current directory
    # from being what "imports ok" proved.
    $import = Invoke-StdoutOnly -Exe $mcpPython '-I' '-c' "import mcp, windows_mcp, importlib.metadata as md; print(md.version('mcp'), md.version('fastmcp'))"
    $importOut = (@($import.Out) -join ' ').Trim()
    if ($import.Exit -ne 0) {
        Write-Error ('the staged interpreter cannot import the server and its runtime: ' + $importOut + ' ' + $import.Err.Trim())
        exit 1
    }
    # Counted rather than indexed. `($reported -split '\s+')[1]` printed an empty field when the
    # interpreter answered with one token, so the line that exists to prove the environment said
    # "fastmcp <something>" reported nothing at all and stayed green.
    $imported = @((($importOut -split '\s+') | Where-Object { $_ }))
    if ($imported.Count -lt 2) {
        Write-Error "the staged interpreter answered `"$importOut`" where two versions were expected"
        exit 1
    }
    $envBytes = (Get-ChildItem -LiteralPath $mcpEnvRoot -Recurse -File | Measure-Object Length -Sum).Sum
    Write-Host ("  ok    {0}  mcp {1}  fastmcp {2}  [{3:N0} MB]" -f $mcpEnvRoot, $imported[0], $imported[1], ($envBytes / 1MB)) -ForegroundColor DarkGreen

    # (Which chromium the bundle stages used to be settled here against the staged environment's
    # own `playwright` manifest — 0b's pick-by-highest became check-by-wanted, both halves of the
    # named build, the headless shell included, because that is what the bundled search row's
    # driver actually launches (ADR-182, after the 2026-11-13 "Executable doesn't exist" bug).
    # The driver left with the row on 2026-11-14 (ADR-183): the staged environment holds no
    # `playwright` and launches no browser, so there is no manifest left to name a build and no
    # second half to demand. `-BrowserCache` staging goes back to 0b's pick-by-highest chromium
    # build, which `maximus\browser\discovery.py` reads with `--executable-path` for the node
    # server — the consumer that was there before the search row ever arrived.)
}

# ------------------------------------------------------------------ 0c. the help site
# Generated here, with its own checks treated as a build failure, for the same reason the whisper
# and browser checks sit above: the expensive failure is a three-minute PyInstaller run that ends
# in "the manual in this bundle describes settings this build does not have". `help-site.py` writes
# `help\settings.html` out of `SettingsService.describe()` and then reads the hand-written pages
# back, failing on a link that lands nowhere, a dotted path in `<code>` that is not a setting, a
# page that loads no stylesheet, a setting missing from the reference, and a setting with no
# sentence. It is idempotent, and `backend\tests\test_help_site.py` compares the committed page byte
# for byte with what the current code generates. Running it here *does* rewrite the committed page
# when the two disagree — which is why the hashes above are taken first and section 2a prints a warn
# naming the file: a build that changes this file is a build that was already failing a test, and the
# repair has to be visible rather than silent. Running it here is not redundancy: the tests are what a
# developer runs, this is what a release runs, and a release built from a tree nobody tested has
# neither.
Step 'help: the reference generated, and the site checked'
Push-Location -LiteralPath $root
try {
    $helpOut = @(Invoke-Uv python scripts\help-site.py)
    if ($LASTEXITCODE -ne 0) {
        $helpOut | ForEach-Object { Write-Host $_ }
        Write-Error 'help-site.py failed - the help folder does not describe this build'
        exit 1
    }
    Write-Host ("  ok    {0}" -f ($helpOut | Select-Object -First 1)) -ForegroundColor DarkGreen
}
finally { Pop-Location }

# ------------------------------------------------------------------- 1. the sidecar
$sidecarDir = Join-Path $dist 'sidecar-dir\maximus-backend'
# PyInstaller's analysis scratch: `.toc`, `.pyz`, build logs. Named once, because the step below
# writes it and the last step of this script removes it. Measured 2026-10-23 on this machine: 305 MB
# under `dist\build` left behind by a recipe that never once said it was there, in a directory a
# person is told to trust for the release.
$sidecarWorkpath = Join-Path $dist 'build\sidecar'
if ($SkipSidecar) {
    Step 'sidecar (skipped)'
    if (-not (Test-Path -LiteralPath (Join-Path $sidecarDir 'maximus-backend.exe'))) {
        Write-Error "-SkipSidecar was asked for and there is no sidecar to reuse: $sidecarDir"
        exit 1
    }
}
else {
    Step 'sidecar: PyInstaller, onedir'
    Push-Location -LiteralPath (Join-Path $root 'backend')
    try {
        # `--extra whisper`, `--extra piper`, `--extra rag` and `--group build` name what this run
        # needs from an environment this script will not change. The checks at the top of the file
        # refused a `-Whisper` build, a build carrying the voice, or a build carrying retrieval, whose
        # extra is missing; a missing `pyinstaller` fails here with uv's own words, and the pre-flight
        # above already named `uv sync --extra piper --group build` for a machine that has no
        # environment at all.
        $extra = @()
        if ($Whisper) { $extra += @('--extra', 'whisper') }
        if ($Piper) { $extra += @('--extra', 'piper') }
        if ($Rag) { $extra += @('--extra', 'rag') }
        # Started from empty. PyInstaller rewrites everything in here anyway, so a leftover is never
        # read for its contents — which is the problem: an analysis file from a different recipe can
        # sit in the same folder and make a later failure ambiguous about which run produced it.
        # Left in place when the build fails, because that is the moment scratch is worth having.
        if (Test-Path -LiteralPath $sidecarWorkpath) { Remove-Item -LiteralPath $sidecarWorkpath -Recurse -Force }
        Invoke-Uv @extra --group build pyinstaller --noconfirm `
            --distpath (Join-Path $dist 'sidecar-dir') `
            --workpath $sidecarWorkpath `
            packaging\maximus-backend.spec | Select-Object -Last 3
        if ($LASTEXITCODE -ne 0) { Write-Error 'pyinstaller failed'; exit 1 }
    }
    finally { Pop-Location }
}

# ------------------------------------------------- 1b. the stamp this build carries about itself
#
# A bundle has no git history: it is a folder of binaries, and the only date it can honestly name is
# the one taken here, at build time. `backend/maximus/about.py` reads this file first and falls back to
# a live git read only for a source checkout, so the About panel of a shipped build can say "built
# 2026-10-21 at 03:14, from commit 253bb07" instead of "I cannot tell you when I was made".
#
# Written *beside the sidecar*, not into the staged folder, because that is the moment it describes.
# `-SkipSidecar` reuses a backend built on some earlier day, possibly out of an earlier commit, and a
# stamp taken at staging time handed that older backend today's commit and today's date: the panel
# named a build that had never happened. Beside the executable the stamp travels with the backend it
# describes, and a reused sidecar arrives carrying the stamp of the build that made it. `about.py`'s
# `roots()` searches the executable's own folder before the bundle root, so this is the copy it reads.
#
# Written even when git cannot answer, with `built_at` set and the commit fields empty: the build date
# is the part that matters, and a missing commit is a gap the panel states, not a reason to write
# nothing. `dirty` is recorded rather than refused — a bundle built from an uncommitted tree is a thing
# that happens on a machine like this one, and the honest answer is to say so on the screen that names
# the commit.
Step 'build stamp'
$stampPath = Join-Path $sidecarDir 'build-info.json'
if ($SkipSidecar -and (Test-Path -LiteralPath $stampPath)) {
    # Say nothing new. This run did not build the backend, so it cannot name the commit it was built
    # from, and the stamp already beside it does.
    Write-Host "  ok    reusing the stamp the reused sidecar already carries: $stampPath" -ForegroundColor DarkGreen
}
elseif ($SkipSidecar) {
    # A sidecar with no stamp of its own — one built before this step existed. The only date this run
    # can honestly give for that backend is the moment its own executable was written, and it cannot
    # name a commit at all: this checkout's HEAD says nothing about the tree that build came out of,
    # and writing it would be the exact lie this block was moved to stop telling.
    $sidecarExe = Get-Item -LiteralPath (Join-Path $sidecarDir 'maximus-backend.exe')
    $stamp = [ordered]@{
        built_at    = $sidecarExe.LastWriteTime.ToString('yyyy-MM-ddTHH:mm:sszzz')
        commit      = ''
        commit_date = ''
        commits     = 0
        dirty       = $false
    }
    [System.IO.File]::WriteAllText(
        $stampPath,
        ($stamp | ConvertTo-Json -Compress) + "`n",
        [System.Text.UTF8Encoding]::new($false)
    )
    Write-Host ("  warn  the reused sidecar carries no stamp - build-info.json names its executable's own write time ({0}) and no commit" -f $stamp.built_at) -ForegroundColor Yellow
}
else {
    # The version rides along so `make-installer.ps1` can cross-check the payload against the label
    # it is about to write: the version step above reads *this checkout*, and a `dist` staged before a
    # bump wrapped in a post-bump label sits outside that proof. This branch only — the two above
    # describe sidecars this run did not build, and stamping them with this checkout's version would
    # be the same lie this block was moved beside the sidecar to stop telling. `make-installer.ps1`
    # treats a payload with no version field as one that predates this rule and says so out loud.
    $stamp = [ordered]@{
        built_at    = (Get-Date).ToString('yyyy-MM-ddTHH:mm:sszzz')
        version     = $script:agreedVersion
        commit      = ''
        commit_date = ''
        commits     = 0
        dirty       = $false
    }
    $gitTool = Get-Command git -ErrorAction SilentlyContinue
    if ($gitTool) {
        $head = @(& git -C $root log -1 --format='%h|%aI' 2>$null)
        if ($LASTEXITCODE -eq 0 -and $head.Count -eq 1 -and $head[0] -match '^([^|]+)\|(.+)$') {
            $stamp.commit = $Matches[1]
            $stamp.commit_date = $Matches[2]
            $count = @(& git -C $root rev-list --count HEAD 2>$null)
            if ($LASTEXITCODE -eq 0 -and $count.Count -eq 1) { $stamp.commits = [int]$count[0] }
            $status = @(& git -C $root status --porcelain 2>$null)
            $stamp.dirty = ($LASTEXITCODE -eq 0 -and $status.Count -gt 0)
        }
    }
    # Written with the same no-BOM rule the shipped `readme.txt` is checked against below: this file is
    # read by `json.loads`, and a BOM makes that a parse error — which would land the panel on the "the
    # stamp is unreadable" branch, the one outcome this block exists to avoid.
    [System.IO.File]::WriteAllText(
        $stampPath,
        ($stamp | ConvertTo-Json -Compress) + "`n",
        [System.Text.UTF8Encoding]::new($false)
    )
    if ($stamp.commit) {
        Write-Host ("  ok    build-info.json: {0} from {1}, {2} commits, version {3}{4}" -f $stamp.commit, $stamp.built_at, $stamp.commits, $stamp.version, $(if ($stamp.dirty) { ' (dirty tree)' } else { '' })) -ForegroundColor DarkGreen
    }
    else {
        Write-Host ("  warn  build-info.json carries a build date, version {0}, and no commit - git did not answer in {1}" -f $stamp.version, $root) -ForegroundColor Yellow
    }
}

# The weights go *inside* the sidecar directory, next to the executable that reads them:
# `shipped_models_dir` resolves them relative to `sys.executable`, and the sidecar directory is
# the one location Tauri's own resource layout guarantees travels with the app — which is also
# why they are staged here rather than into `portable\Maximus` directly. `tauri.bundle.json` maps
# `dist\sidecar-dir\maximus-backend` to `maximus-backend`, so an installer built from this directory
# carries the model with no extra resource entry, and a bundle unpacked anywhere can still find it.
# Copy-Item materialises the cache's symlinks into real files, which is what a bundle unpacked on
# a machine without developer-mode symlink support needs; the loader only asks if the file is there.
if ($Whisper) {
    $shipped = Join-Path $sidecarDir 'models\whisper'
    if (Test-Path -LiteralPath $shipped) { Remove-Item -LiteralPath $shipped -Recurse -Force }
    $source = Join-Path $modelCache $modelRepo
    New-Item -ItemType Directory -Path (Join-Path $shipped $modelRepo) -Force | Out-Null
    # `refs` and `trees` are what tells the loader which snapshot directory is the current one;
    # without `refs\main` a cache lookup cannot resolve a revision and `local_files_only=True`
    # turns that into "the model is not here" — the one answer a shipped bundle must never give.
    foreach ($part in @('refs', 'trees')) {
        $partDir = Join-Path $source $part
        if (Test-Path -LiteralPath $partDir) {
            Copy-Item -LiteralPath $partDir (Join-Path $shipped (Join-Path $modelRepo $part)) -Recurse
        }
    }
    # The snapshots, and only the snapshots. The cache keeps its payloads in a content-addressed
    # `blobs` directory and links each snapshot file into it, and a copy that walks the whole
    # repository writes the same bytes twice: measured 2026-10-19 on the `base` model, a whole-tree
    # copy staged 295,766,789 bytes where the model itself is 147,883,848. `voice/whisper.py` looks
    # for `snapshots/*/model.bin` and huggingface_hub resolves a revision through `refs`, so nothing
    # on either side of that boundary reads `blobs` — it is dead weight in a bundle that travels.
    foreach ($revision in @(Get-ChildItem -LiteralPath (Join-Path $source 'snapshots') -Directory)) {
        Copy-Item -LiteralPath $revision.FullName (Join-Path $shipped (Join-Path $modelRepo "snapshots\$($revision.Name)")) -Recurse
    }
    # Counted here rather than at step 0, because the two counts answer different questions. The
    # cache stores its payloads once and links to them, and a link measured by this shell reads as
    # zero bytes: step 0 reported 2,666,316 bytes for a model that is 147,883,848. What ships is
    # what the copy left behind, so that is what gets reported and what the readme header quotes.
    $stagedModelBytes = (Get-ChildItem -LiteralPath (Join-Path $shipped $modelRepo) -Recurse -File |
        Measure-Object Length -Sum).Sum
    Write-Host ("  ok    {0} materialised beside the sidecar  [{1:N0} bytes]" -f `
        $modelRepo, [double]$stagedModelBytes) -ForegroundColor DarkGreen
}
else {
    # A build that did not ask for the recogniser must not carry its weights. The staging directory
    # is not wiped between runs: `-SkipSidecar` reuses `dist\sidecar-dir` whole, and a build that
    # does run PyInstaller only rewrites what it lays out itself, so weights an earlier `-Whisper`
    # run staged sit in `models\whisper` and ride into the next bundle — ~148 MB beside a sidecar
    # that has no ctranslate2 in it, in a release whose own readme header says it cannot hear. The
    # flags decide what the bundle claims, so the bytes follow the claim. Said out loud rather than
    # deleted in silence: whoever made the earlier run is entitled to know its weights left.
    $staleWeights = Join-Path $sidecarDir 'models\whisper'
    if (Test-Path -LiteralPath $staleWeights) {
        $staleBytes = (Get-ChildItem -LiteralPath $staleWeights -Recurse -File | Measure-Object Length -Sum).Sum
        Remove-Item -LiteralPath $staleWeights -Recurse -Force
        Write-Host ("  ok    dropped models\whisper left behind by an earlier -Whisper build  [{0:N0} bytes]" -f `
            [double]$staleBytes) -ForegroundColor DarkGreen
    }
}

# The voices go beside the executable for the same reason the weights do: it is the one location
# Tauri's own resource layout guarantees arrives with the app, and `tts_piper.py:shipped_models_dir`
# resolves it as `Path(sys.executable).parent / "models" / "piper"`. Staged next to `maximus.exe`
# instead they would sit where nothing looks for them, and the panel would report "no voice found"
# about a bundle holding two of them. Copied and never fetched, and copied flat: unlike the whisper
# cache there is no revision to resolve here, because `scripts\fetch-piper-voices.py` hashed the
# bytes and wrote the two files it hashed.
if ($Piper) {
    $shippedVoices = Join-Path $sidecarDir 'models\piper'
    if (Test-Path -LiteralPath $shippedVoices) { Remove-Item -LiteralPath $shippedVoices -Recurse -Force }
    New-Item -ItemType Directory -Path $shippedVoices -Force | Out-Null
    foreach ($voice in $voiceNames) {
        foreach ($ext in @('.onnx', '.onnx.json')) {
            Copy-Item -LiteralPath (Join-Path $voiceCache "$voice$ext") (Join-Path $shippedVoices "$voice$ext")
        }
    }
    # Counted from the copy and not from the directory it came from, the same way the whisper weights
    # are: the number a person is being given is the number this bundle carries.
    $stagedVoiceBytes = (Get-ChildItem -LiteralPath $shippedVoices -Recurse -File |
        Measure-Object Length -Sum).Sum
    Write-Host ("  ok    {0} voice(s) beside the sidecar  [{1:N0} bytes]" -f `
        $voiceNames.Count, [double]$stagedVoiceBytes) -ForegroundColor DarkGreen
}
else {
    # The same rule one directory over, and the same reason: a `-NoPiper` build has no piper engine
    # in the sidecar either (`--extra piper` is not passed to PyInstaller), so voices an earlier
    # build staged there are 63 MB apiece of nothing — and `make-installer.ps1` reads that directory
    # by glob to decide whether to report a payload as silent, so a leftover would make it call a
    # `-NoPiper` release a speaking one.
    $staleVoices = Join-Path $sidecarDir 'models\piper'
    if (Test-Path -LiteralPath $staleVoices) {
        $staleVoiceBytes = (Get-ChildItem -LiteralPath $staleVoices -Recurse -File | Measure-Object Length -Sum).Sum
        Remove-Item -LiteralPath $staleVoices -Recurse -Force
        Write-Host ("  ok    dropped models\piper left behind by an earlier build  [{0:N0} bytes]" -f `
            [double]$staleVoiceBytes) -ForegroundColor DarkGreen
    }
}

# The embedder weights go beside the executable for the same reason the voice data does: it is the
# one location `maximus\rag\embedder.py:shipped_cache_dir` can resolve without knowing where the
# person unpacked the bundle. They are staged by the fetch script rather than by a `Copy-Item` here,
# for two reasons. The trim rule is the fetcher's knowledge — an HF cache keeps its payloads in
# `blobs` and links every snapshot file into it, so a whole-tree copy writes the same 137 MB three
# times over (measured 413,325,656 against 138,016,942), and NSIS copies a link that leaves the
# payload as a dead file. And staging is where that knowledge can be *checked*: `--stage` loads the
# tree it just wrote under `HF_HUB_OFFLINE=1` and asks it for one vector from that directory alone,
# so a bundle never carries 138 MB of weights its own loader cannot find.
if ($Rag) {
    $shippedWeights = Join-Path $sidecarDir 'models\rag'
    if (Test-Path -LiteralPath $shippedWeights) { Remove-Item -LiteralPath $shippedWeights -Recurse -Force }
    $ragStage = (Invoke-Uv python (Join-Path $root 'scripts\fetch-embedder-model.py') --stage $ragCache $shippedWeights) -join "`n"
    if ($LASTEXITCODE -ne 0) {
        Write-Error ("staging the embedder weights failed (exit $LASTEXITCODE): " +
            (($ragStage -split "`n" | Select-Object -Last 2) -join ' '))
        exit 1
    }
    $stagedRagBytes = (Get-ChildItem -LiteralPath $shippedWeights -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    Write-Host ("  ok    {0} trimmed and materialised beside the sidecar  [{1:N0} bytes]" -f `
        $ragModel, [double]$stagedRagBytes) -ForegroundColor DarkGreen
    Write-Host ("        {0}" -f (($ragStage -split "`n" | Where-Object { $_ -match '^\s+(staged|offline load)' } |
        ForEach-Object { $_.Trim() }) -join '  |  ')) -ForegroundColor DarkGray
}
else {
    # The same rule as the other two: `dist\sidecar-dir` is not wiped between runs, so weights an
    # earlier build staged would ride into a `-NoRag` release that has no `fastembed` in it and whose
    # own readme says the extra is not installed — 138 MB of nothing, in a bundle that travels.
    $staleRag = Join-Path $sidecarDir 'models\rag'
    if (Test-Path -LiteralPath $staleRag) {
        $staleRagBytes = (Get-ChildItem -LiteralPath $staleRag -Recurse -File | Measure-Object Length -Sum).Sum
        Remove-Item -LiteralPath $staleRag -Recurse -Force
        Write-Host ("  ok    dropped models\rag left behind by an earlier build  [{0:N0} bytes]" -f `
            [double]$staleRagBytes) -ForegroundColor DarkGreen
    }
}

# The help site goes inside the sidecar directory too, for the same reason the weights do: it is the
# one location Tauri's resource layout guarantees arrives with the app, and `helppages.py` resolves
# it as `Path(sys.executable).parent / "help"`. Copied next to `maximus.exe` instead, it would sit
# where nothing looks for it and the Help button would never be drawn. The whole folder goes —
# generated page, hand-written pages, stylesheet and script together — because every page's
# navigation links all the others, so a partial copy is a site of dead links. Nothing at open time
# generates or downloads anything: the button hands the browser a file that is already here.
$helpStaged = Join-Path $sidecarDir 'help'
if (Test-Path -LiteralPath $helpStaged) { Remove-Item -LiteralPath $helpStaged -Recurse -Force }
# `-Path` and not `-LiteralPath`: `New-Item` has no `-LiteralPath` at all. Measured 2026-10-29 —
# `(Get-Command New-Item).Parameters` lists no such name, and passing one raises "A parameter
# cannot be found that matches parameter name 'LiteralPath'", which is what ended a
# `-Browser -McpTools` run at this line, after the sidecar freeze and the build stamp and before
# anything reached `dist\portable\Maximus`. Its `-Path` does not glob on creation either: a
# directory named `p[1]` and a file inside it were both made literally, where `Get-ChildItem -Path`
# on that same directory answered 0 entries and `-LiteralPath` answered 1.
New-Item -ItemType Directory -Path $helpStaged -Force | Out-Null
# One child at a time, by literal path. `(Join-Path $root 'help\*')` looks like a folder and is
# parsed as a *pattern*: a repository living under a directory whose name carries `[` or `]` — a
# perfectly ordinary path on Windows — would match nothing, and the step below would then report
# "no HTML page was staged" about a help folder that is sitting right there.
Get-ChildItem -LiteralPath (Join-Path $root 'help') -Force | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $helpStaged -Recurse
}
$script:helpPages = @(Get-ChildItem -LiteralPath $helpStaged -Filter '*.html' -File)
$helpBytes = (Get-ChildItem -LiteralPath $helpStaged -Recurse -File | Measure-Object Length -Sum).Sum
if ($script:helpPages.Count -eq 0) {
    Write-Error "no HTML page was staged into $helpStaged - the Help button would be hidden"
    exit 1
}
Write-Host ("  ok    help staged beside the sidecar  [{0} pages, {1:N0} bytes]" -f `
    $script:helpPages.Count, [double]$helpBytes) -ForegroundColor DarkGreen

$sidecarBytes = (Get-ChildItem -LiteralPath $sidecarDir -Recurse -File | Measure-Object Length -Sum).Sum
Write-Host ("  {0}  [{1:N0} bytes]" -f $sidecarDir, $sidecarBytes)

# -------------------------------------------------------------------- 2. the notices
Step 'notices: the licence texts that have to travel'
Push-Location -LiteralPath $root
try {
    # The recipe, not the generator, decides which tool-server environment the bundle carries.
    # `dist\.tools\mcp\python` sits there between builds whether this one asked for it or not, and a
    # notices file that read the directory by glob would credit a plain bundle with 114 licences it
    # does not ship - a false statement in a legal document, in the other direction from the one the
    # generator's dev-group subtraction exists to stop. Measured 2026-10-27: the first `-McpTools`
    # bundles shipped that environment and the notices named none of it.
    $mcpArg = if ($McpTools) { $mcpEnvRoot } else { 'none' }
    Invoke-Uv python scripts\license-report.py --notices dist\THIRD-PARTY-NOTICES.md --mcp-env $mcpArg |
        Select-String -Pattern 'wrote'
    if ($LASTEXITCODE -ne 0) { Write-Error 'license-report.py failed'; exit 1 }
}
finally { Pop-Location }

# ------------------------------------------------------------------ 2a. what the recipe changed
Step 'the two generated files that live in the tree'
$rewritten = @()
foreach ($generated in @('help\settings.html', 'LICENSES.md')) {
    $path = Join-Path $root $generated
    if (-not (Test-Path -LiteralPath $path)) { $rewritten += "$generated (written by this build, absent before)"; continue }
    $now = Get-DriftHash -Path $path
    if (-not $script:treeDrift.ContainsKey($generated)) { $rewritten += "$generated (new in this build)"; continue }
    if ($script:treeDrift[$generated] -ne $now) { $rewritten += $generated }
}
if ($rewritten) {
    Write-Host ("  warn  this build rewrote {0}" -f ($rewritten -join ', ')) -ForegroundColor Yellow
    Write-Host '        the committed copy did not match what this build reads. The bundle carries the'
    Write-Host '        regenerated, correct file; the working tree now holds an uncommitted change.'
    Write-Host '        Commit it.'
    # Which of the two drifted decides whether a test would have caught this, and the sentence used to
    # claim one did either way. Measured 2026-11-02: a build rewrote LICENSES.md because the venv had
    # gained `tzdata` the day before, and the suite had passed over that stale file all day - the tests
    # that read it compare its own sentences with its own table, never with the machine.
    if ($rewritten -contains 'help\settings.html') {
        Write-Host '        `help\settings.html`: `test_the_reference_on_disk_is_the_generated_one` in'
        Write-Host '        `backend\tests\test_help_site.py` fails on this drift, so the suite already knows.'
    }
    if ($rewritten -contains 'LICENSES.md') {
        Write-Host '        LICENSES.md: no test sees this drift - its tests check the file against itself,'
        Write-Host '        not against what is installed, so a stale copy passes every gate until a build'
        Write-Host '        regenerates it. That is why this step compares hashes instead.'
    }
} else {
    Write-Host '  ok    both generated files already matched this build; nothing in the tree changed' -ForegroundColor DarkGreen
}

# -------------------------------------------------------------------- 2b. the web bundle
# `cargo build --release --features custom-protocol` embeds `app\dist` — tauri.conf.json's
# `frontendDist` — and it embeds whatever is *there*, which is why the page is built here rather
# than assumed current. Without that feature nothing is embedded at all; see step 3.
# `beforeBuildCommand` belongs to `tauri build`, which this script deliberately
# does not run (no installer, so no makensis download), so until now the staged shell carried the
# output of some earlier, unrelated `npm run build`. Measured 2026-10-19 on this machine's `app\dist`
# before this step existed: a build from before the current source, a `.js.map` beside every chunk,
# and a live per-launch session token compiled into `index-*.js`.
#
# The token gets there because Vite loads `app\.env.local` in *every* mode, a production build
# included, and `scripts\dev.ps1` writes that file holding the current launch's token. Nothing in the
# shipped app reads those two values — the shell injects `window.__MAXIMUS__` — but a token inside a
# released file is a credential in a directory someone will zip and send to another machine, which is
# exactly what this script's output is for. So the file is moved out of Vite's reach for the duration,
# and the two things that must not travel are then checked on the artefact rather than assumed from
# the config.
Step 'web: the bundle the shell embeds (npm run build, dev endpoint file moved aside)'
$appDir = Join-Path $root 'app'
$webDist = Join-Path $appDir 'dist'
$envLocal = Join-Path $appDir '.env.local'
$envHeld = Join-Path $appDir '.env.local.packaging-held'
$devToken = $null
if (Test-Path -LiteralPath $envLocal) {
    $tokenLine = Select-String -LiteralPath $envLocal -Pattern '^VITE_MAXIMUS_TOKEN=(.+)$' |
        Select-Object -First 1
    if ($tokenLine) { $devToken = $tokenLine.Matches[0].Groups[1].Value.Trim() }
    Move-Item -LiteralPath $envLocal $envHeld -Force
}
try {
    Push-Location -LiteralPath $appDir
    try {
        # `npm run build` is `tsc -b && vite build`, so this is also the type check the release
        # bundle was previously skipping: a shell built around a page that does not compile is a
        # bundle that fails on the target machine and nowhere else.
        & npm.cmd run build 2>&1 | Select-Object -Last 8
        if ($LASTEXITCODE -ne 0) { Write-Error "npm run build failed (exit $LASTEXITCODE)"; exit 1 }
    }
    finally { Pop-Location }
}
finally {
    # Back whether the build succeeded or not: the dev window this machine is running reads that
    # file, and a packaging step that left it renamed would look like a broken launcher.
    if (Test-Path -LiteralPath $envHeld) { Move-Item -LiteralPath $envHeld $envLocal -Force }
}

$maps = @(Get-ChildItem -LiteralPath $webDist -Recurse -File -Filter '*.map')
if ($maps) {
    Write-Error (
        'the web bundle carries source maps: {0} — a shipped bundle is not a debugging session; ' +
        'the whole TypeScript tree is one DevTools press away' -f (($maps | ForEach-Object Name) -join ', ')
    )
    exit 1
}
if ($devToken) {
    # `Contains` and not `-like "*$devToken*"`. A wildcard character inside the token would turn the
    # guard that keeps a credential out of a released folder into a guard that matches nothing and
    # reports the bundle clean — and the token is only hex by today's convention, not by any rule
    # this file enforces. The same ordinal test is what the page-embedding check below uses.
    $leaked = @(Get-ChildItem -LiteralPath $webDist -Recurse -File | Where-Object {
        # Cast to [string] because `Get-Content -Raw` on an empty file answers with nothing at all,
        # and a method call on that is an error this script would report as its own failure.
        $_.Length -lt 8MB -and
            ([string](Get-Content -LiteralPath $_.FullName -Raw)).Contains($devToken, [System.StringComparison]::Ordinal)
    })
    if ($leaked) {
        Write-Error (
            'the dev session token is compiled into: {0}' -f (($leaked | ForEach-Object Name) -join ', ')
        )
        exit 1
    }
}
$webBytes = (Get-ChildItem -LiteralPath $webDist -Recurse -File | Measure-Object Length -Sum).Sum
Write-Host ("  {0}  [{1:N0} bytes]" -f $webDist, $webBytes)

# ---------------------------------------------------------------------- 3. the shell
Step 'shell: cargo build --release --features custom-protocol (no installer, so no makensis download)'
Push-Location -LiteralPath (Join-Path $root 'app\src-tauri')
try {
    # The feature is not decoration: `generate_context!` chooses dev vs prod from it alone
    # (`tauri-macros` passes `dev: cfg!(not(feature = "custom-protocol"))`), and in dev with a
    # `devUrl` in the config it embeds an *empty* asset map and points the window at the dev
    # server. `cargo build --release` without it therefore builds a shell with no page in it.
    cargo build --release --features custom-protocol 2>&1 | Select-Object -Last 3
    if ($LASTEXITCODE -ne 0) { Write-Error 'cargo build --release --features custom-protocol failed'; exit 1 }
}
finally { Pop-Location }
$shellExe = Join-Path $root 'app\src-tauri\target\release\maximus.exe'
if (-not (Test-Path -LiteralPath $shellExe)) { Write-Error "no shell executable at $shellExe"; exit 1 }

# The page has to be *inside* the exe, so the artefact is checked for it rather than trusted.
# Measured 2026-10-19: nine packaged builds had been built without the feature, and the window
# each one opened said "127.0.0.1 a refusé de se connecter" — it was asking a vite dev server
# for a page. The portable probe launched all nine, read the shell's launch line off stdout,
# checked the port, the endpoints and the processes, and never looked at the window. A build
# step that reports success while shipping an error page is the failure this guard exists for.
$builtIndex = Join-Path $webDist 'index.html'
if (-not (Test-Path -LiteralPath $builtIndex)) { Write-Error "no built page at $builtIndex"; exit 1 }
$pageRefs = @([regex]::Matches((Get-Content -LiteralPath $builtIndex -Raw), '(?<=src=")[^"]+|(?<=href=")[^"]+') |
    ForEach-Object { $_.Value } | Where-Object { $_ -like '/assets/*' } | Select-Object -Unique)
if ($pageRefs.Count -eq 0) { Write-Error "the built page at $builtIndex references no /assets/ file"; exit 1 }
$shellText = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($shellExe))
$missing = @($pageRefs | Where-Object { -not $shellText.Contains($_) })
if ($missing) {
    Write-Error (
        'the shell does not embed the page: {0} absent from maximus.exe — the window would load ' +
        'the dev server instead, and on a machine that is not running one that is a ' +
        'connection-refused screen' -f ($missing -join ', ')
    )
    exit 1
}
Write-Host ("  maximus.exe embeds {0} page asset(s): {1}" -f $pageRefs.Count, ($pageRefs -join ', '))

# ----------------------------------------------------------------------- 4. staging
# The layout is the bundle's layout, not a convenience: on Windows Tauri resolves its resource
# directory to the executable's own folder, so `sidecar.rs` looks for
# `<exe dir>\maximus-backend\maximus-backend.exe` and nowhere else. Staging it any other way would
# test a shape no shipped build has.
Step "staging: $stage"
if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
New-Item -ItemType Directory -Path $stage -Force | Out-Null
Copy-Item -LiteralPath $shellExe (Join-Path $stage 'maximus.exe')
Copy-Item -LiteralPath $sidecarDir (Join-Path $stage 'maximus-backend') -Recurse
Copy-Item -LiteralPath (Join-Path $dist 'THIRD-PARTY-NOTICES.md') (Join-Path $stage 'THIRD-PARTY-NOTICES.md')
# The tree's own terms travel beside the third-party texts (ADR-103): a bundle that carries 295
# licence texts of other people's code and no licence of its own is the defect SECURITY.md §8
# carried for a year. Guarded rather than assumed - a staging step that copied a missing file
# would stage nothing and say nothing.
$licenceFile = Join-Path $root 'LICENSE'
if (-not (Test-Path -LiteralPath $licenceFile)) {
    Write-Error "no LICENSE at the repository root - the tree must state its terms (ADR-103)"
    exit 1
}
Copy-Item -LiteralPath $licenceFile (Join-Path $stage 'LICENSE')

# ------------------------------------------------- 4b. the same stamp, at the bundle root
#
# The stamp itself was taken beside the sidecar, at step 1b, and arrives here inside the copied
# `maximus-backend` folder. This is a copy of it, not a second stamp: `about.py`'s `roots()` looks
# beside the executable first and at the bundle root second, and the notices file it also reads is
# staged at the root, so a person digging in the folder finds the same answer either way. Two stamps
# that could disagree is the failure this avoids — one taken when the backend was built and one taken
# when the folder was assembled, which is a date about the copy.
Step 'build stamp (bundle root)'
if (-not (Test-Path -LiteralPath $stampPath)) {
    Write-Error "no build stamp beside the sidecar: $stampPath - the About panel of this bundle would say it cannot tell when it was made"
    exit 1
}
Copy-Item -LiteralPath $stampPath (Join-Path $stage 'build-info.json') -Force
Write-Host ("  ok    {0} also at the bundle root" -f (Join-Path $stage 'build-info.json')) -ForegroundColor DarkGreen

# ------------------------------------------------------- 4c. the tools, in the bundle's layout
# `tools/` next to the app, not inside the sidecar directory, because that is the address the two
# readers already look at: `maximus/browser/discovery.py` resolves the MCP server as
# `<bundle root>/tools/node_modules/@playwright/mcp/cli.js` with the `node.exe` beside it, and
# `maximus/skills/downloads.py::_entry_candidates` resolves the fetcher as
# `<bundle root>/tools/node_modules/skills/bin/cli.mjs` and then finds its runtime three
# directories up. Two tests pin those shapes from the reader's side —
# `tests/test_browser.py::test_a_bundled_server_is_found_next_to_the_node_it_ships_with` and
# `tests/test_skills_downloads.py::test_the_fetcher_is_found_where_the_bundle_put_it`. The staging
# here and the reading there agree on a layout with no shared constant between them, which is why
# those tests exist.
#
# The skill fetcher and the runtime are staged on every build; the Playwright pair only on a
# `-Browser` one. That asymmetry is 0b's and 0d's: the fetcher is a feature the window always
# offers, and the browser tooling is a switch.
Step "tools: $(Join-Path $stage 'tools')"
$tools = Join-Path $stage 'tools'
New-Item -ItemType Directory -Path $tools -Force | Out-Null
Copy-Item -LiteralPath $script:nodeExe (Join-Path $tools 'node.exe')

# One `node_modules` for both tool sets, deduplicated by name: the two closures are walked from two
# different manifests and could meet somewhere in the middle, and copying the same package twice
# into the same directory is a copy that overwrites itself.
$stagedPackages = @()
$stagedNames = [System.Collections.Generic.HashSet[string]]::new()
foreach ($package in (@($skillPackages) + @($browserPackages))) {
    if (-not $stagedNames.Add($package.Name)) { continue }
    $target = Join-Path $tools ("node_modules\" + ($package.Name -replace '/', '\'))
    New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force | Out-Null
    Copy-Item -LiteralPath $package.Dir $target -Recurse
}

# Wrappers, because the bundle should be usable without anyone knowing where the entry points live.
# `%~dp0` keeps them relative to the bundle, so the folder can be moved. The browser-cache line is
# what lets the CLI find a staged chromium instead of downloading one — measured on 2026-10-15, the
# CLI's own default is the installed Chrome channel, so that line only matters on a machine with no
# browser at all. Maximus itself runs `node.exe` against the entry point directly, so these are for
# a person standing at the folder.
$wrappers = @(
    @{ File = 'skills.cmd'; Entry = 'node_modules\skills\bin\cli.mjs'; Rem = @(
        'rem Generated by scripts\package.ps1. Runs the pinned skills CLI with the node.exe this',
        'rem bundle carries, so it works on a machine with no Node.js installed. Maximus runs that',
        'rem entry point itself; this file is here so you can run the same copy by hand.'
    ) }
)
if ($browserTier) {
    $wrappers += @(
        @{ File = 'playwright-cli.cmd'; Entry = 'node_modules\@playwright\cli\playwright-cli.js'; Rem = @(
            'rem Generated by scripts\package.ps1 -Browser. Runs the pinned Playwright tooling with',
            'rem the node.exe this bundle carries, so it works on a machine with no Node.js installed.'
        ) },
        @{ File = 'playwright-mcp.cmd'; Entry = 'node_modules\@playwright\mcp\cli.js'; Rem = @(
            'rem Generated by scripts\package.ps1 -Browser. Runs the pinned Playwright tooling with',
            'rem the node.exe this bundle carries, so it works on a machine with no Node.js installed.'
        ) }
    )
}
foreach ($wrapper in $wrappers) {
    @(
        '@echo off'
        $wrapper.Rem
        'setlocal'
        'if exist "%~dp0ms-playwright" set "PLAYWRIGHT_BROWSERS_PATH=%~dp0ms-playwright"'
        ('"%~dp0node.exe" "%~dp0' + $wrapper.Entry + '" %*')
        'endlocal'
    ) | Set-Content -LiteralPath (Join-Path $tools $wrapper.File) -Encoding ascii
}

# The staged entry points, run from the staged directory. `--version` is the cheapest thing that
# proves the copied entry point, the copied packages and the copied node agree with each other; a
# bundle whose node cannot load its own package is a packaging failure, not a runtime surprise. No
# browser is launched here — that is what portable-probe.mjs measures — and no search is run here,
# because a search reaches the network and this script says it makes no network calls.
$script:stagedToolVersions = @{}
$checks = @(@{ Label = 'skills'; Entry = 'node_modules\skills\bin\cli.mjs' })
if ($browserTier) {
    $checks += @(
        @{ Label = 'playwright-mcp'; Entry = 'node_modules\@playwright\mcp\cli.js' },
        @{ Label = 'playwright-cli'; Entry = 'node_modules\@playwright\cli\playwright-cli.js' }
    )
}
foreach ($check in $checks) {
    # `Invoke-StdoutOnly` rather than `2>&1`: only stdout may become a value here, and the tool's own
    # stderr is printed and dropped. The reason is written out on the helper, next to `Invoke-Uv`.
    $run = Invoke-StdoutOnly -Exe (Join-Path $tools 'node.exe') (Join-Path $tools $check.Entry) '--version'
    if ($run.Exit -ne 0) {
        Write-Host "  FAIL  the staged $($check.Label) would not run under the staged node (exit $($run.Exit))" -ForegroundColor Red
        Write-Host ((@($run.Out) -join "`n") + "`n" + $run.Err)
        exit 1
    }
    # `@()` is load-bearing, not decoration. A tool that prints one line — which is every tool here —
    # makes the pipeline yield a bare string, and indexing that gives a `[char]`, which has no `Trim`.
    # Measured on the probe at `dist\probe\versioncheck.ps1`, against the staged copy, on 2026-11-02.
    $reported = @((@($run.Out) -join "`n") -split "`r?`n" | Where-Object { $_.Trim() })
    if ($reported.Count -eq 0) {
        Write-Host "  FAIL  the staged $($check.Label) exited 0 and printed no version on stdout" -ForegroundColor Red
        Write-Host $run.Err
        exit 1
    }
    $version = $reported[0].Trim()
    # Failed here rather than at the end. The readme/start.ps1 ASCII check below is the backstop for
    # the whole header, and it is what stopped the 2026-11-02 build — but it runs after the sidecar is
    # frozen and the shell is compiled, so it stopped a build ten minutes into itself for a string read
    # in step 4c. A version that cannot go into an ASCII file is a packaging failure the moment it is
    # read, and saying so here costs nothing.
    if ($version -match '[^\x20-\x7E]') {
        Write-Host ("  FAIL  the staged {0} printed a version that cannot go into an ASCII file: [{1}]" -f
            $check.Label, ($version -replace '[^\x20-\x7E]', '?')) -ForegroundColor Red
        exit 1
    }
    $script:stagedToolVersions[$check.Label] = $version
    Write-Host ("  ok    staged {0} --version → {1}" -f $check.Label, $version) -ForegroundColor DarkGreen
    if ($run.Err.Trim()) {
        Write-Host "        ($($check.Label) wrote to stderr; printed here, kept out of the bundle's instructions)" -ForegroundColor DarkYellow
        foreach ($line in ($run.Err -split "`r?`n")) {
            if ($line.Trim()) { Write-Host ('          ' + ($line -replace '[^\x20-\x7E]', '?')) -ForegroundColor DarkYellow }
        }
    }
}

if ($BrowserCache) {
    # One build: 0b's pick, the highest `chromium-*` in the machine's cache that holds a
    # chrome.exe. ADR-182 grew a second half here — the `chromium_headless_shell` build the
    # bundled search row's python playwright driver names in its own manifest — and ADR-183
    # retired that driver and the second half with it. The one build staged is the one
    # `maximus\browser\discovery.py` resolves for the node server's `--executable-path`.
    $stagedBrowserDirs = @($script:browserCacheDir)
    Step ("browser cache: " + (Join-Path $stage 'tools\ms-playwright') + '\(' + ($stagedBrowserDirs -join ', ') + ')')
    $stagedCache = Join-Path $stage 'tools\ms-playwright'
    New-Item -ItemType Directory -Path $stagedCache -Force | Out-Null
    # The whole directory, markers included: `INSTALLATION_COMPLETE` is how Playwright tells a
    # finished download from a half one, and dropping it would make a staged browser unreadable.
    foreach ($stagedBrowserDir in $stagedBrowserDirs) {
        Copy-Item -LiteralPath (Join-Path $script:browserCacheRoot $stagedBrowserDir) (Join-Path $stagedCache $stagedBrowserDir) -Recurse
    }
}

# The tool-server environment, in the layout `maximus\mcp\bundled.py` reads:
# `<bundle root>/tools/mcp/python/python.exe`, with its packages in that interpreter's own
# `Lib\site-packages`. The *contents* of the fetched directory are copied rather than the
# directory itself, so the path a person's `mcp_servers.json` ends up holding does not name a
# patch version — and the version is checked from the `.dist-info` names, which 0e already did.
#
# Nothing here fetches, and nothing at runtime installs: the environment is bytes this script
# copies, which is what makes the portable probe able to say "this bundle runs the row with no
# network" and mean it.
if ($McpTools) {
    Step "tool servers: $(Join-Path $stage 'tools\mcp\python')"
    $stagedPython = Join-Path $tools 'mcp\python'
    New-Item -ItemType Directory -Path $stagedPython -Force | Out-Null
    # One child at a time, by literal path, for the reason the help folder above gives: `*` is a
    # pattern, and a pattern built out of a path that carries `[` matches nothing — which here would
    # stage an empty environment and let the size check below be the thing that notices. `-Force` on
    # the enumeration is what keeps the hidden files an installed CPython carries in the copy; a
    # wildcard copy drops them.
    Get-ChildItem -LiteralPath $mcpEnvRoot -Force | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $stagedPython -Recurse
    }

    # Wrappers for a person standing at the folder, spelled exactly the way the row is spelled in
    # `mcp_servers.json` — same interpreter, same `-m` module call, no launcher exe. A `.cmd`
    # whose command line differs from the one the app writes is a wrapper that tests something
    # other than what ships.
    # One wrapper, because the shipped row is one. (ADR-182 gave the retired search wrapper a
    # `PLAYWRIGHT_BROWSERS_PATH` line of its own — a `.cmd` beside the folder had to drive the
    # browsers the folder staged, the same guard the node wrappers carry; it died with the row,
    # and the node wrappers still carry theirs for the CLI.)
    foreach ($server in @(
        @{ File = 'windows-mcp.cmd'; Module = 'windows_mcp serve' }
    )) {
        $wrapperLines = @(
            '@echo off'
            'rem Generated by scripts\package.ps1 -McpTools. Starts the pinned server from the',
            'rem Python environment this bundle carries, exactly as Maximus starts it: the row in',
            'rem mcp_servers.json holds this same interpreter and these same arguments. Maximus',
            'rem starts it itself when the row is switched on in the tool servers panel.',
            'setlocal',
            ('"%~dp0mcp\python\python.exe" -m ' + $server.Module + ' %*'),
            'endlocal'
        )
        $wrapperLines | Set-Content -LiteralPath (Join-Path $tools $server.File) -Encoding ascii
    }

    # The staged copy, run from the staged directory: the interpreter, its site-packages and the
    # two packages have to agree after the copy, because a copy that dropped a `.pyd` is a bundle
    # whose row fails at the first tool call rather than here. `-I` again, so what this proves is
    # the staged environment and not anything in the current directory.
    $stagedImport = Invoke-StdoutOnly -Exe (Join-Path $stagedPython 'python.exe') '-I' '-c' "import mcp, windows_mcp, importlib.metadata as md; print(md.version('windows-mcp'), md.version('mcp'))"
    if ($stagedImport.Exit -ne 0) {
        Write-Host '  FAIL  the staged tool-server environment would not import the server' -ForegroundColor Red
        Write-Host ((@($stagedImport.Out) -join ' ') + ' ' + $stagedImport.Err.Trim())
        exit 1
    }
    # Two tokens, counted rather than indexed — the reason counting beats indexing is written out
    # above, where 0e proves the same environment before it is copied. (The third token used to be
    # the retired search package, and the fourth the playwright whose number decided which chromium
    # build the staged cache had to hold — both left with ADR-183.)
    $stagedVersions = @((((@($stagedImport.Out) -join ' ').Trim() -split '\s+') | Where-Object { $_ }))
    if ($stagedVersions.Count -lt 2) {
        Write-Host ("  FAIL  the staged tool-server environment answered `"{0}`" where two versions were expected" -f (@($stagedImport.Out) -join ' ')) -ForegroundColor Red
        exit 1
    }
    $script:stagedToolVersions['mcp-env'] = ($stagedVersions -join ' ')
    Write-Host ("  ok    staged environment imports the server: {0}" -f ($stagedVersions -join ' ')) -ForegroundColor DarkGreen
    $stagedBytes = (Get-ChildItem -LiteralPath $stagedPython -Recurse -File | Measure-Object Length -Sum).Sum
    if ($stagedBytes -lt 0.9 * $envBytes) {
        Write-Host ("  FAIL  staged {0:N0} MB of the {1:N0} MB that was fetched" -f ($stagedBytes / 1MB), ($envBytes / 1MB)) -ForegroundColor Red
        exit 1
    }
    Write-Host ("  ok    {0:N0} MB staged" -f ($stagedBytes / 1MB)) -ForegroundColor DarkGreen
}

# The microphone's ffmpeg, in the layout `maximus\voice\capture.py` reads: `<bundle root>\
# tools\ffmpeg\ffmpeg.exe`. `shipped_ffmpeg` finds it by walking up from the sidecar executable —
# two levels for a PyInstaller onedir — and `find_ffmpeg` then prefers it over `PATH`, which is the
# whole of what makes a bundle that needs no ffmpeg installed on the machine it lands on.
#
# No stale-directory branch here, unlike the whisper weights one step earlier, and the difference is
# worth stating rather than leaving to a reader who adds one: `tools\` is under `$stage`, which step
# 4 deletes and recreates on every run, so a `-NoFfmpeg` build cannot inherit an ffmpeg from an
# earlier one. `dist\sidecar-dir` is the directory `-SkipSidecar` reuses whole, which is why the
# weights needed that branch and this does not.
if ($Ffmpeg) {
    Step "ffmpeg: $(Join-Path $stage 'tools\ffmpeg')"
    $stagedFfmpeg = Join-Path $tools 'ffmpeg'
    New-Item -ItemType Directory -Path $stagedFfmpeg -Force | Out-Null
    # One child at a time by literal path, the rule the tool-server copy above gives: `*` is a
    # pattern, and a path is a name.
    Get-ChildItem -LiteralPath $ffmpegSourceDir -Force | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $stagedFfmpeg -Recurse
    }

    # The staged copy, run from the staged directory. `-version` is not a formality here: the exe
    # resolves its seven DLLs through the import table at process start, so a copy that lost
    # `avcodec-63.dll` does not print a warning, it does not start. And the banner has to be the line
    # the pre-flight read, because "a file went missing" and "this is a different build than the one
    # that was checked" are different facts and only the version string tells them apart.
    $stagedFfmpegRun = Invoke-StdoutOnly -Exe (Join-Path $stagedFfmpeg 'ffmpeg.exe') '-hide_banner' '-version'
    $stagedBanner = @(@($stagedFfmpegRun.Out) | Where-Object { $_ -like 'ffmpeg version*' } | Select-Object -First 1)
    if ($stagedFfmpegRun.Exit -ne 0 -or $stagedBanner.Count -eq 0) {
        Write-Host '  FAIL  the staged ffmpeg would not run under the DLLs staged beside it' -ForegroundColor Red
        Write-Host ((@($stagedFfmpegRun.Out) -join "`n") + "`n" + $stagedFfmpegRun.Err)
        exit 1
    }
    if ([string]$stagedBanner[0] -ne $ffmpegBanner) {
        Write-Host '  FAIL  the staged ffmpeg is not the build the pre-flight checked' -ForegroundColor Red
        Write-Host "        pre-flight: $ffmpegBanner"
        Write-Host "        staged:     $($stagedBanner[0])"
        exit 1
    }
    Write-Host ("  ok    staged ffmpeg runs under its own DLLs: {0}" -f $stagedBanner[0]) -ForegroundColor DarkGreen

    # The command the product runs, run from the staged directory. `-list_devices` writes to stderr at
    # info level and its exit code is worth nothing: measured on this machine, the installed build
    # exits 1 whatever it finds and the bundled n9.0.2 exits 0. So the answer is the device lines in
    # stderr and never the code. This opens no stream: it
    # enumerates, records nothing, and asks nothing of a microphone. A machine with no microphone at
    # all is a machine this bundle is not for, so that case is named and not failed.
    $stagedDevices = Invoke-StdoutOnly -Exe (Join-Path $stagedFfmpeg 'ffmpeg.exe') `
        '-hide_banner' '-f' 'dshow' '-list_devices' 'true' '-i' 'dummy'
    if ($stagedDevices.Err -match 'Unknown input format') {
        Write-Host '  FAIL  the staged ffmpeg has no dshow input, so it cannot capture a microphone at all' -ForegroundColor Red
        exit 1
    }
    $deviceLines = @(($stagedDevices.Err -split "`r?`n") | Where-Object { $_ -match '\(audio\)' })
    if ($deviceLines.Count -eq 0) {
        Write-Host '  note  dshow listed no audio device on this build machine - the staged copy answered,' -ForegroundColor Yellow
        Write-Host '        and a bundle is for other machines; this line measures the binary, not a microphone'
    }
    else {
        $names = @($deviceLines | ForEach-Object { if ($_ -match '"([^"]+)"') { $matches[1] } })
        Write-Host ("  ok    dshow through the staged copy lists {0} audio device(s): {1}" -f `
            $deviceLines.Count, ($names -join ', ')) -ForegroundColor DarkGreen
    }
    $stagedFfmpegBytes = (Get-ChildItem -LiteralPath $stagedFfmpeg -Recurse -File | Measure-Object Length -Sum).Sum
    if ($stagedFfmpegBytes -ne $ffmpegSourceBytes) {
        Write-Host ("  FAIL  staged {0:N0} of the {1:N0} bytes that were fetched" -f `
            [double]$stagedFfmpegBytes, [double]$ffmpegSourceBytes) -ForegroundColor Red
        exit 1
    }
    Write-Host ("  ok    {0:N0} bytes staged, which is what dist\.tools\ffmpeg holds" -f `
        [double]$stagedFfmpegBytes) -ForegroundColor DarkGreen
}

# The tool panel's uv, in the layout `maximus\mcp\bundles.py:find_uv` reads: `<bundle root>\
# tools\uv\uv.exe`. The finder looks there before it looks on `PATH`, and a uv-type `.mcpb`
# bundle whose manifest names no command is launched as `uv run --directory <unpacked bundle>
# <entry_point>` — which is what the fetch-uv.ps1 check of `run --directory` pins. On every
# build, behind no switch, for the reason the header gives: a bundle that expected a system uv
# could install those bundles only on machines that already have one.
Step "uv: $(Join-Path $tools 'uv')"
$stagedUv = Join-Path $tools 'uv'
New-Item -ItemType Directory -Path $stagedUv -Force | Out-Null
# One child at a time by literal path, the rule the ffmpeg copy above gives: `*` is a pattern,
# and a path is a name. The source directory holds exactly uv.exe, the two licence texts and the
# provenance note — fetch-uv.ps1 stages uv.exe out of the archive and nothing else, and the
# licence texts are fetched from the tag because the zip carries none.
Get-ChildItem -LiteralPath $uvSourceDir -Force | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $stagedUv -Recurse
}

# The staged copy, run from the staged directory, for the same reason ffmpeg's is run there —
# "a file went missing" and "this is a different build than the one that was checked" are
# different facts and only the banner tells them apart. uv.exe is one self-contained file, so
# there is no import table that can lose DLLs the way ffmpeg's can; what this run can fail for
# is the banner, and it fails for it exactly as ffmpeg does.
$stagedUvRun = Invoke-StdoutOnly -Exe (Join-Path $stagedUv 'uv.exe') '--version'
$stagedUvBanner = @(@($stagedUvRun.Out) | Where-Object { $_ -like 'uv *' } | Select-Object -First 1)
if ($stagedUvRun.Exit -ne 0 -or $stagedUvBanner.Count -eq 0) {
    Write-Host '  FAIL  the staged uv would not run from the staged directory' -ForegroundColor Red
    Write-Host ((@($stagedUvRun.Out) -join "`n") + "`n" + $stagedUvRun.Err)
    exit 1
}
if ([string]$stagedUvBanner[0] -ne $uvBanner) {
    Write-Host '  FAIL  the staged uv is not the build the pre-flight checked' -ForegroundColor Red
    Write-Host "        pre-flight: $uvBanner"
    Write-Host "        staged:     $($stagedUvBanner[0])"
    exit 1
}
Write-Host ("  ok    staged uv runs from the staged directory: {0}" -f $stagedUvBanner[0]) -ForegroundColor DarkGreen

# The byte-total check ffmpeg's copy does one step earlier, and it earns its keep here as much
# as there: four files, and a copy that quietly dropped the licence texts would otherwise be
# caught only by the artefact list at the end — after every expensive step has run.
$stagedUvBytes = (Get-ChildItem -LiteralPath $stagedUv -Recurse -File | Measure-Object Length -Sum).Sum
if ($stagedUvBytes -ne $uvSourceBytes) {
    Write-Host ("  FAIL  staged {0:N0} of the {1:N0} bytes that were fetched" -f `
        [double]$stagedUvBytes, [double]$uvSourceBytes) -ForegroundColor Red
    exit 1
}
Write-Host ("  ok    {0:N0} bytes staged, which is what dist\.tools\uv holds" -f `
    [double]$stagedUvBytes) -ForegroundColor DarkGreen

# The bundle this build ships inside itself (ADR-159), in the layout `SHIPPED_BUNDLES` reads:
# `<bundle root>\tools\mcp_bundles\corresync_0.9.4.mcpb`. There is no staged-copy re-run here,
# because the uv step re-runs a banner and this archive has no banner that would not mean
# executing the server inside it; the whole obligation of this step is that the bytes arrive
# whole, so the byte-total check does the work the banner does for uv. The product reads the
# file again at first unpack — against the digest in the code, which is the check that matters
# on the machine that receives this folder, not on the machine that built it.
Step "corresync: $(Join-Path $tools 'mcp_bundles')"
$stagedCor = Join-Path $tools 'mcp_bundles'
New-Item -ItemType Directory -Path $stagedCor -Force | Out-Null
# One child at a time by literal path, the ffmpeg rule again: a path is a name, not a pattern.
Get-ChildItem -LiteralPath $corSourceDir -Force | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $stagedCor -Recurse
}
$stagedCorBytes = (Get-ChildItem -LiteralPath $stagedCor -Recurse -File | Measure-Object Length -Sum).Sum
if ($stagedCorBytes -ne $corSourceBytes) {
    Write-Host ("  FAIL  staged {0:N0} of the {1:N0} bytes that were fetched" -f `
        [double]$stagedCorBytes, [double]$corSourceBytes) -ForegroundColor Red
    exit 1
}
Write-Host ("  ok    {0:N0} bytes staged, which is what dist\.tools\mcp_bundles holds" -f `
    [double]$stagedCorBytes) -ForegroundColor DarkGreen

# --------------------------------------------- 4d. what a stranger on another machine reads first
# Staged rather than hand-dropped: a bundle whose instructions come from whoever remembered to
# copy them is a bundle whose instructions drift away from the bundle. `readme.txt` gets a header
# generated from *this run*, because "what this build contains" is a fact about the build and not
# about a text file — the same reason the notices file is generated rather than maintained. Both
# files are ASCII, because the reader may open them with Windows PowerShell 5.1 or Notepad on a
# machine with no UTF-8 default, and a mojibake instruction is a missing instruction.
Step "instructions: readme.txt, start.ps1"
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'portable\start.ps1') (Join-Path $stage 'start.ps1')

# Taken from the number step 0 already proved — not re-read from one of the five manifests, and not
# papered over. `tauri.conf.json` is one of the five stamps that step proved agree (the same set
# `backend\tests\test_about.py` pins), so this readme line and the installer's `${VERSION}` label
# come from the one already-agreed number instead of a second read that could disagree. The old
# `catch { 'unknown' }` shipped a readme header announcing "version unknown" to the stranger holding
# the folder — for a file whose whole job is to tell that stranger what build they are holding, the
# honest response to not knowing is to stop building, not to print the gap and carry on.
$appVersion = $script:agreedVersion
if (-not $appVersion) {
    Write-Error 'the version step did not leave an agreed version behind - readme.txt would have to say "version unknown", and that is a build that should not finish'
    exit 1
}
$shellItem = Get-Item -LiteralPath (Join-Path $stage 'maximus.exe')
$sidecarItem = Get-Item -LiteralPath (Join-Path $stage 'maximus-backend\maximus-backend.exe')
# Measured here because the static instructions below used to carry a number for it - "about 150 MB
# of disk for this build" - and every flag added since then made that sentence wrong: a
# `-Browser -McpTools` build is several times 150 MB, and a default build is under 50. Whoever is
# deciding whether to copy this folder onto a laptop wants the size of the folder they are holding,
# and only this script can know it. readme.txt is the one file not in the count, because it is the
# file being written; the line says so rather than rounding the difference away.
$payloadFiles = @(Get-ChildItem -LiteralPath $stage -Recurse -File)
$payloadBytes = ($payloadFiles | Measure-Object Length -Sum).Sum
$header = @(
    '================================================================================'
    " BUILT BY scripts\package.ps1  -  $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
    '================================================================================'
    ''
    ('   version            {0}' -f $appVersion)
    ('   window             maximus.exe  {0} bytes' -f (Format-Plain $shellItem.Length))
    ('   backend            maximus-backend\maximus-backend.exe  {0} bytes' -f (Format-Plain $sidecarItem.Length))
    ('   this folder        {0} MB in {1} files, measured during the build - this file is' -f
        (Format-PlainMb ($payloadBytes / 1MB)), $payloadFiles.Count)
    '                        the one thing in the folder not counted in that number'
    ('   browser tooling    {0}' -f $(if ($browserTier) { 'staged in tools\, with its own node.exe' } else { 'NOT in this build (built without -Browser)' }))
    if ($browserTier) {
        foreach ($label in @('playwright-mcp', 'playwright-cli')) {
            if ($script:stagedToolVersions.ContainsKey($label)) {
                ('                      {0} {1}' -f $label, $script:stagedToolVersions[$label])
            }
        }
    }
    # Named on every build, because it is on every build: the skills panel offers a search of the
    # public skill index, and that offer exists because this copy of the fetcher is next to the
    # window. The version is the one the staged copy reported when it was run from the staged
    # directory at step 4c, not the one the manifest claimed.
    ('   skill fetcher      skills {0} in tools\node_modules, run by the node.exe above - the' -f $script:stagedToolVersions['skills'])
    '                        skills panel searches the index and installs from it with no Node.js'
    '                        installed on this machine, and tools\skills.cmd runs the same copy'
    ('   staged browser     {0}' -f $(if ($BrowserCache) { 'staged in tools\ms-playwright' } else { 'not staged - the tools drive an Edge or Chrome already on the machine' }))
    ('   tool servers       {0}' -f $(if ($McpTools) { 'staged in tools\mcp\python - windows-mcp,' } else { 'NOT staged (built without -McpTools) - the windows-mcp' }))
    if ($McpTools) {
        '                        listed in the tool servers panel and switched'
        '                        off until you turn it on. No uv, no network.'
    } else {
        '                        row needs uvx on PATH, and will say it'
        '                        could not find it until you install uv or remove the row.'
    }
    ('   speech recogniser  {0}' -f $(if ($Whisper) {
        "staged (faster-whisper $WhisperModel, $(Format-Plain $stagedModelBytes) bytes of weights in maximus-backend\models\whisper)"
    } else { 'NOT staged (built with -NoWhisper) - the recogniser built into' }))
    if (-not $Whisper) {
        '                        Windows is used instead, and the voice report in the'
        '                        settings panel says which one the window hears with.'
    }
    ('   speech output      {0}' -f $(if ($Piper) {
        'staged in maximus-backend\models\piper - the French' } else {
        'NOT staged (built with -NoPiper) - the voice is' }))
    if ($Piper) {
        '                        and the English voice the product names, copied beside'
        '                        the sidecar. It speaks the answer on this machine, on'
        '                        the CPU: no download, no network, no voice pack.'
    } else {
        '                        Piper, and a Piper with no voice in it says so rather'
        '                        than quietly using the Windows one. Fetch the pair with'
        '                        scripts\fetch-piper-voices.py, or choose "system" in the'
        '                        settings panel to speak with the voice Windows installed.'
    }
    # Named on every build, because the microphone is the one part of the audio chain a folder cannot
    # show by itself: what opens the device is an ffmpeg, and until 2026-11-03 no build of this
    # script carried one - the standing risk written down as ADR-084. The backend says so in its own
    # words ("ffmpeg was not found, so microphone capture is unavailable"), but that sentence lands
    # in a log in a data directory, where nobody standing at a fresh install is looking. Section 7 of
    # the instructions below is the long version, and start.ps1 prints which copy it found either way.
    ('   microphone           {0}' -f $(if ($Ffmpeg) { 'this bundle carries its own ffmpeg, in' } else { 'capture needs an ffmpeg on this machine - this' }))
    if ($Ffmpeg) {
        "                        tools\ffmpeg - $ffmpegVersion and the libraries it"
        '                        links against, with its licence text and a note saying'
        '                        where the bytes came from beside them. The window uses'
        '                        that copy before it looks on PATH, and the voice report'
        '                        says which of the two answered.'
    } else {
        '                        bundle carries no copy of it. start.ps1 prints which one'
        '                        it found, and the window reports the microphone as'
        '                        unavailable rather than pretending to listen.'
    }
    # Named on every build, because it is on every build since 2026-11-09 (ADR-164). Said plainly in
    # both directions, because the two failure shapes are opposite: a build that carries the payload
    # has weights on the machine that no feature is using yet, and a build that does not has a
    # settings row an installed machine can never turn on. Neither is described as the other.
    ('   documents            {0}' -f $(if ($Rag) {
        "staged ($ragModel, $(Format-Plain $stagedRagBytes) bytes in maximus-backend\models\rag)"
    } else { 'NOT staged (built with -NoRag) - this build' }))
    if ($Rag) {
        '                        The embedder and the document readers are inside the'
        '                        bundle and run on the CPU: no download, no network, no'
        '                        model pack to fetch. Document retrieval ships switched'
        '                        on (ADR-198), and it still needs a Qdrant database you'
        '                        start yourself: with none listening, the two documents'
        '                        tools say the database is not there. This'
        '                        build has no panel for choosing folders yet.'
    } else {
        '                        build cannot embed or index a document: the retrieval'
        '                        extra is not inside it, and an installed machine has no'
        '                        uv and no way to add one. A build that wants it runs'
        '                        scripts\fetch-embedder-model.py and drops the -NoRag flag.'
    }
    # Named on every build, because it is on every build: the tool panel installs `.mcpb`
    # tool-server bundles, and a manifest that says server type `uv` (or `node`) needs that
    # runtime on the machine — so the bundle carries both, and the install asks the machine for
    # neither. The version comes from the banner, and the staging step above has already checked
    # that the copy inside the bundle answers that same line.
    ('   runtimes             this bundle carries its own uv {0} and node.exe under' -f $uvVersion)
    '                        tools\, so tool-server bundles whose manifest names uv or'
    '                        node install and run here even if this machine has neither'
    '                        installed; tools\uv also holds the licence texts and a note'
    '                        naming where those bytes came from.'
    # Named on every build, because the row it seeds is seeded on every build: on a first run
    # with no server list yet, the window unpacks this archive through its own bundle installer
    # and lists a mail server - on from the first launch since ADR-198. The line exists because
    # "a thing in my panel that can read my mail appeared out of nowhere" belongs in the
    # instructions, not in a surprise - and the honest half of that sentence is now the account.
    '   mail & calendar      the Corresync tool-server bundle rides under'
    '                        tools\mcp_bundles. The first time the window runs on a machine'
    '                        with no server list yet, it unpacks that archive - checking the'
    '                        bytes against a hash it carries - and lists a corresync row in'
    '                        the tool servers panel, switched on (ADR-198). It has no mail'
    '                        account until you add one, and until then it has nothing of'
    '                        yours to read; switch the row off in the panel if this machine'
    '                        should not run it. Its tools arrive classified, and the panel'
    '                        is where each tier can be changed.'
    ('   help               {0} pages in maximus-backend\help - the Help button in the' -f $script:helpPages.Count)
    '                        window opens them in your browser, and help\index.html'
    '                        opens from the file manager if the window will not open'
    ''
    '   Start it with start.ps1: it checks the machine, prints one line per check,'
    '   and then opens the window. Section 4 of this file is the one to read if the'
    '   window opens and no answer ever arrives.'
    ''
)
$header + (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'portable\README.txt')) |
    Set-Content -LiteralPath (Join-Path $stage 'readme.txt') -Encoding utf8

# The property these two files exist to have: they are readable on a machine this build will never
# meet. Checked rather than assumed, because the header above is generated — a future line in it
# could arrive from somewhere with a different idea about encoding, and a mojibake instruction is a
# missing instruction. A BOM would be the same failure in the other direction, so the byte count is
# the test rather than the encoding parameter.
foreach ($shipped in @('readme.txt', 'start.ps1')) {
    $shippedBytes = [System.IO.File]::ReadAllBytes((Join-Path $stage $shipped))
    $stray = @($shippedBytes | Where-Object { $_ -gt 127 })
    if ($stray.Count -gt 0) {
        Write-Host ("  FAIL  {0} carries {1} non-ASCII bytes - it will be read on a codepage this build cannot know" -f $shipped, $stray.Count) -ForegroundColor Red
        exit 1
    }
    Write-Host ("  ok    {0} is ASCII-only - {1} bytes" -f $shipped, (Format-Plain $shippedBytes.Length)) -ForegroundColor DarkGreen
}

$expected = @(
    'maximus.exe',
    'maximus-backend\maximus-backend.exe',
    'maximus-backend\_internal',
    'THIRD-PARTY-NOTICES.md',
    # The tree's own terms, staged at step 4 and named here too. The staging step refuses a
    # repository with no `LICENSE`, which covers the file being absent; it does not cover the copy
    # coming away short, and a bundle that lost its licence still runs perfectly.
    'LICENSE',
    # The stamp the About panel reads its build date from (ADR-071). Named here because the panel
    # falls back to "this build cannot name the moment it was made" when it is absent, and a bundle
    # that lost the file would still run perfectly — which is exactly the kind of loss a build
    # notice catches and a person running the folder never sees.
    'build-info.json',
    'readme.txt',
    'start.ps1',
    # The help is not optional in a build, and it is not conditional on a flag either: the window
    # draws the Help button because the sidecar found `index.html`, so a bundle that lost the folder
    # loses the button and nobody notices. `help.css` and `help.js` are named alongside because a
    # folder that arrived with the pages and not the stylesheet is a wall of unstyled text, which is
    # the one thing a page written for someone in trouble cannot afford.
    'maximus-backend\help\index.html',
    'maximus-backend\help\settings.html',
    'maximus-backend\help\help.css',
    'maximus-backend\help\help.js',
    # The fetcher, on every build and behind no switch. Named because the panel decides whether to
    # offer a search by looking for exactly this file at launch: a bundle that lost it still opens,
    # still answers, and quietly says "no skill fetcher on this machine" forever.
    'tools\node.exe',
    'tools\node_modules\skills\bin\cli.mjs',
    'tools\skills.cmd'
)
# Every package the closure at 0d named has to be in the folder, checked against the closure rather
# than against a list typed here: the day `skills` gains a dependency, this line follows it, and a
# bundle that lost one of them fails here instead of at the first search.
foreach ($package in $skillPackages) {
    $expected += "tools\node_modules\$($package.Name -replace '/', '\')"
}
if ($Whisper) { $expected += "maximus-backend\models\whisper\$modelRepo" }
if ($Rag) {
    # Named deeper than one folder, for the reason the piper voices are named down to the file: the
    # failure this list is here for is a tree that arrived and lost something. The snapshot's `.onnx`
    # is the one byte that makes the difference between "the weights are staged" and "the loader can
    # start", and `refs\main` is what lets it resolve which snapshot is current. The repository
    # directory is read from the staged tree rather than spelled here, because it is named for the
    # Hugging Face repository and not for the registry key the product pins.
    $ragRoot = Join-Path $sidecarDir 'models\rag'
    $expected += 'maximus-backend\models\rag'
    foreach ($repo in @(Get-ChildItem -LiteralPath $ragRoot -Directory -ErrorAction SilentlyContinue)) {
        $expected += "maximus-backend\models\rag\$($repo.Name)"
        foreach ($part in @('refs', 'snapshots')) {
            if (-not (Test-Path -LiteralPath (Join-Path $repo.FullName $part))) { continue }
            $expected += "maximus-backend\models\rag\$($repo.Name)\$part"
        }
        foreach ($graph in @(Get-ChildItem -LiteralPath $repo.FullName -Recurse -File -Filter '*.onnx' -ErrorAction SilentlyContinue)) {
            $expected += "maximus-backend\models\rag\$($graph.FullName.Substring($ragRoot.Length + 1))"
        }
    }
}
if ($Ffmpeg) {
    # The exe, and the two files that make the copy conveyable. Named separately because the failure
    # they are here for is not "the folder is missing" — the staging step above would have failed on
    # that — it is "the folder arrived and lost one file", and a tools\ffmpeg holding an exe and seven
    # DLLs and no licence text looks exactly as staged as one that has it.
    $expected += @(
        'tools\ffmpeg\ffmpeg.exe',
        'tools\ffmpeg\LICENSE.txt',
        'tools\ffmpeg\PROVENANCE.txt'
    )
}
# The uv and its three documents, on every build and behind no switch. The same named-file reason
# as ffmpeg one entry earlier, and it bites harder here: the release zip carries no licence text,
# so the fetched texts beside the exe are the only thing that makes this copy conveyable, and a
# tools\uv holding uv.exe alone still runs perfectly.
$expected += @(
    'tools\uv\uv.exe',
    'tools\uv\LICENSE-APACHE',
    'tools\uv\LICENSE-MIT',
    'tools\uv\PROVENANCE.txt'
)
# The bundle this build ships with, on every build and behind no switch, for the sharpest reason
# of any entry here: `SHIPPED_BUNDLES` names this exact path, and a bundle that lost the archive
# changes nothing a person can see - the first start simply finds no archive and seeds no row,
# which is the dev-checkout path, silently. The name is spelled twice on purpose (pre-flight and
# here) and once in the code, and the pre-flight refuses the two agreeing on a name the code does
# not name; a pin that moves has to be moved in all three, deliberately.
$expected += @(
    'tools\mcp_bundles\corresync_0.9.4.mcpb',
    'tools\mcp_bundles\PROVENANCE.txt'
)
if ($Piper) {
    # Both halves of every voice named, because the half that goes missing is the half a directory
    # listing still makes look right: the weights arrive, the sidecar does not, and the bundle speaks
    # nothing. `-f` and not `"$voice.onnx"`: inside a double-quoted string PowerShell reads `.onnx`
    # as a property of the name and interpolates nothing.
    foreach ($voice in $voiceNames) {
        $expected += ('maximus-backend\models\piper\{0}.onnx' -f $voice)
        $expected += ('maximus-backend\models\piper\{0}.onnx.json' -f $voice)
    }
}
if ($browserTier) {
    $expected += @(
        'tools\node_modules\@playwright\mcp\cli.js',
        'tools\node_modules\@playwright\cli\playwright-cli.js',
        'tools\node_modules\playwright-core',
        'tools\playwright-cli.cmd',
        'tools\playwright-mcp.cmd'
    )
}
if ($BrowserCache) {
    $expected += "tools\ms-playwright\$script:browserCacheDir\chrome-win64\chrome.exe"
    # ADR-182 appended the staged headless shell's exe to this list — the half a directory listing
    # makes look right is the half that goes missing, and every headless call of the search row
    # resolved to it. ADR-183 retired the driver that launched it, so nothing stages a shell and
    # nothing here may demand one.
}

foreach ($entry in $expected) {
    if (Test-Path -LiteralPath (Join-Path $stage $entry)) { Write-Host "  ok    $entry" -ForegroundColor DarkGreen }
    else { Write-Host "  FAIL  $entry is missing from the staged directory" -ForegroundColor Red; exit 1 }
}

# ------------------------------------------------------ 5. the frozen sidecar, asked directly
# The only honest question about a bundled recogniser: can *this executable* load the model it
# ships? `find_spec` and a directory walk both pass on a bundle that is missing a DLL, because
# neither has executed ctranslate2. The data directory is empty on purpose — a fresh one holds no
# weights, so a successful load can only have come from the ones staged next to the executable.
if ($Whisper) {
    Step "whisper: the frozen sidecar recognises one second of silence (empty data dir, so it must use its own weights)"
    $probeDir = Join-Path ([System.IO.Path]::GetTempPath()) ("maximus-package-whisper-{0}" -f [guid]::NewGuid())
    New-Item -ItemType Directory -Path $probeDir -Force | Out-Null
    $previousDataDir = $env:MAXIMUS_DATA_DIR
    $env:MAXIMUS_DATA_DIR = $probeDir
    try {
        $report = (& (Join-Path $stage 'maximus-backend\maximus-backend.exe') voice --load-model 2>&1) -join "`n"
        $exit = $LASTEXITCODE
    }
    finally {
        if ($null -ne $previousDataDir) { $env:MAXIMUS_DATA_DIR = $previousDataDir }
        else { Remove-Item Env:MAXIMUS_DATA_DIR -ErrorAction SilentlyContinue }
        Remove-Item -LiteralPath $probeDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    $load = $null
    try { $load = ($report | ConvertFrom-Json).model_load } catch { }
    if ($load -and $load.ok) {
        Write-Host ("  ok    whisper {0} loaded in {1} ms, answered {2} in {3} ms" -f `
            $load.model, $load.load_ms, $load.code, $load.latency_ms) -ForegroundColor DarkGreen
    }
    else {
        Write-Host "  FAIL  the frozen sidecar could not load the model (exit $exit)" -ForegroundColor Red
        Write-Host $report
        exit 1
    }
}

# The same question on the other direction of the audio, and the same reason for asking it. A bundle
# can pass `find_spec("piper")` and a directory walk and still be missing the onnxruntime provider
# DLL, the espeak-ng data, or the compiled `espeakbridge` extension — and all three of those survive
# `import piper` and survive `PiperVoice.load`, dying only on the first sentence. `--synthesise` runs
# the two calls the engine runs, and the data directory is empty on purpose: the only voices this
# executable can find are the two staged beside it.
if ($Piper) {
    Step "piper: the frozen sidecar synthesises two sentences (empty data dir, so it must use its own voices)"
    $probeDir = Join-Path ([System.IO.Path]::GetTempPath()) ("maximus-package-piper-{0}" -f [guid]::NewGuid())
    New-Item -ItemType Directory -Path $probeDir -Force | Out-Null
    $previousDataDir = $env:MAXIMUS_DATA_DIR
    $env:MAXIMUS_DATA_DIR = $probeDir
    try {
        $report = (& (Join-Path $stage 'maximus-backend\maximus-backend.exe') voice --synthesise 2>&1) -join "`n"
        $exit = $LASTEXITCODE
    }
    finally {
        if ($null -ne $previousDataDir) { $env:MAXIMUS_DATA_DIR = $previousDataDir }
        else { Remove-Item Env:MAXIMUS_DATA_DIR -ErrorAction SilentlyContinue }
        Remove-Item -LiteralPath $probeDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    $speech = $null
    try { $speech = ($report | ConvertFrom-Json).speech_self_test } catch { }
    if ($speech -and $speech.ok) {
        Write-Host ("  ok    {0} loaded in {1} ms, {2} sentence(s) in {3} ms at {4} Hz x {5} ch" -f `
            $speech.voice, $speech.load_ms, $speech.sentences, $speech.synthesis_ms, `
            $speech.sample_rate, $speech.channels) -ForegroundColor DarkGreen
    }
    else {
        Write-Host "  FAIL  the frozen sidecar could not synthesise a sentence (exit $exit)" -ForegroundColor Red
        Write-Host $report
        exit 1
    }
}

# The same question about the retrieval payload, and one thing the voice checks do not have to ask.
# The first two are the shape above: can *this executable* run the inference library it collected,
# off the weights it staged, with an empty data directory so nothing else is reachable — and
# `HF_HUB_OFFLINE=1` closes the third route a pass could have come from, the network. What is new
# here is a question only a PyInstaller layout can answer: ADR-161's extractor parses a file in a
# `spawn` child process, and a `spawn` child of a frozen executable re-enters this program's own
# entry point. That works only if the bundle's entry module is written to survive being re-entered,
# and the report runs both routes precisely so a build finds out here rather than in front of a
# person's folder of files.
if ($Rag) {
    Step "rag: the frozen sidecar reads a PDF and embeds a sentence (empty data dir, offline, so it can only use its own weights)"
    $ragProbeDir = Join-Path ([System.IO.Path]::GetTempPath()) ("maximus-package-rag-{0}" -f [guid]::NewGuid())
    New-Item -ItemType Directory -Path $ragProbeDir -Force | Out-Null
    $previousDataDir = $env:MAXIMUS_DATA_DIR
    $env:MAXIMUS_DATA_DIR = $ragProbeDir
    $env:HF_HUB_OFFLINE = '1'
    try {
        $ragRun = (& (Join-Path $stage 'maximus-backend\maximus-backend.exe') documents --self-test 2>&1) -join "`n"
        $ragExit = $LASTEXITCODE
    }
    finally {
        if ($null -ne $previousDataDir) { $env:MAXIMUS_DATA_DIR = $previousDataDir }
        else { Remove-Item Env:MAXIMUS_DATA_DIR -ErrorAction SilentlyContinue }
        Remove-Item Env:HF_HUB_OFFLINE -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $ragProbeDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    $documents = $null
    try { $documents = ($ragRun | ConvertFrom-Json).self_test } catch { }
    if (-not $documents) {
        Write-Host "  FAIL  the frozen sidecar's documents report was not readable JSON (exit $ragExit)" -ForegroundColor Red
        Write-Host $ragRun
        exit 1
    }
    if ($ragExit -ne 0 -or -not $documents.ok) {
        Write-Host "  FAIL  the frozen sidecar could not extract and embed (exit $ragExit, code $($documents.code))" -ForegroundColor Red
        Write-Host "        extract: $($documents.extract.code) $($documents.extract.in_process.detail) $($documents.extract.guarded.detail)"
        Write-Host "        embed:   $($documents.embed.code) $($documents.embed.detail)"
        Write-Host "        it looked in: $($documents.embed.cache_roots -join '  ')"
        exit 1
    }
    # The weights it used have to be the ones this bundle staged. An empty data directory rules out
    # the person's own copy, and `HF_HUB_OFFLINE=1` rules out a download; without this line the pass
    # would still be consistent with a cache sitting somewhere else on the build machine.
    $wantedRag = (Join-Path $stage 'maximus-backend\models\rag').ToLowerInvariant()
    $usedRag = [string]$documents.embed.cache_used
    if (-not $usedRag -or $usedRag.ToLowerInvariant() -notlike "$wantedRag*") {
        Write-Host '  FAIL  the frozen sidecar embedded from somewhere other than the staged weights' -ForegroundColor Red
        Write-Host "        expected under $wantedRag"
        Write-Host "        used           $usedRag"
        exit 1
    }
    if (-not $documents.extract.guarded.ok) {
        # Named separately because it is the failure whose fix is a different file: the in-process
        # route passing while the guarded route dies is a bundle-entry-point problem, not a pypdf
        # problem, and the two need different sentences in the log.
        Write-Host '  FAIL  the in-process extractor worked and the guarded one did not' -ForegroundColor Red
        Write-Host "        guarded route: $($documents.extract.code) $($documents.extract.guarded.detail)"
        Write-Host '        the spawn child of a frozen exe re-enters the entry point; packaging\sidecar_entry.py'
        Write-Host '        and maximus\__main__.py are where that is answered'
        exit 1
    }
    if ([int]$documents.embed.width -ne [int]$documents.embed.expected_width) {
        Write-Host ("  FAIL  the frozen sidecar answered {0} dimensions against a promise of {1}" -f `
            $documents.embed.width, $documents.embed.expected_width) -ForegroundColor Red
        exit 1
    }
    Write-Host ("  ok    read {0} characters out of a PDF it wrote (in-process {1} ms, guarded {2} ms)" -f `
        $documents.extract.in_process.chars, $documents.extract.in_process.ms, $documents.extract.guarded.ms) -ForegroundColor DarkGreen
    Write-Host ("  ok    embedded a {0}-wide vector in {1} ms from {2}" -f `
        $documents.embed.width, $documents.embed.load_and_embed_ms, $usedRag) -ForegroundColor DarkGreen
}

# The dialog doors: ADR-172's folder pick and ADR-191's save-as, the two presses an installed
# window takes into the operating system itself. ADR-195 is why this step exists: the spec carried
# `tkinter` on its `excludes` line from before the first door was even born, PyInstaller obeyed,
# and every installed bundle from 172 to 195 answered the person's browse press with the door's own
# refusal sentence while every gate stayed green — the dev venv has Tk, and no scripted tier ever
# opens a dialog on a build machine. An `excludes` line outvotes the import graph, so the honest
# proof is not "the module is importable": it is THIS executable creating a real Tk root,
# withdrawing it, reading both dialog callables and destroying it — showing nothing. Unconditional
# by design, unlike whisper, piper and the embedder: the dialog doors belong to every build.
# Take 1 of this step is the scar it was written with: the frozen exe PASSED — the JSON answered
# ok, tkinter 8.6, both dialogs true — and the step still FAILed, because this machine's leftover
# `AppData\Local\Jarvis` makes the sidecar print the ADR-090 rename warning to stderr, `2>&1`
# folded that warning into the JSON, and `ConvertFrom-Json` handed back a null `$picker`. A proof
# whose mechanism passed being graded FAIL by its own parsing is the instrument lying about the
# mechanism; the sibling steps' two defences — the throwaway `MAXIMUS_DATA_DIR` and
# `Invoke-StdoutOnly`'s split streams — are the lesson, and this step carries both.
Step 'dialogs: the frozen sidecar creates a Tk root and reaches both dialog callables'
$pickerProbeDir = Join-Path ([System.IO.Path]::GetTempPath()) ("maximus-package-picker-{0}" -f [guid]::NewGuid())
New-Item -ItemType Directory -Path $pickerProbeDir -Force | Out-Null
$previousDataDir = $env:MAXIMUS_DATA_DIR
$env:MAXIMUS_DATA_DIR = $pickerProbeDir
try {
    $pickerRun = Invoke-StdoutOnly -Exe (Join-Path $stage 'maximus-backend\maximus-backend.exe') picker --self-test
}
finally {
    if ($null -ne $previousDataDir) { $env:MAXIMUS_DATA_DIR = $previousDataDir }
    else { Remove-Item Env:MAXIMUS_DATA_DIR -ErrorAction SilentlyContinue }
    Remove-Item -LiteralPath $pickerProbeDir -Recurse -Force -ErrorAction SilentlyContinue
}
$pickerOut = ($pickerRun.Out -join "`n")
try { $picker = ($pickerOut | ConvertFrom-Json).self_test } catch { }
if ($pickerRun.Exit -ne 0 -or -not $picker -or -not $picker.ok) {
    Write-Host "  FAIL  the frozen sidecar cannot open its dialog doors (exit $($pickerRun.Exit), code $($picker.code))" -ForegroundColor Red
    Write-Host $pickerOut
    if ($pickerRun.Err) { Write-Host "        stderr: $($pickerRun.Err)" -ForegroundColor Red }
    exit 1
}
Write-Host ("  ok    tkinter {0} (Tcl/Tk {1}): folder and save dialogs reachable; root created, withdrawn and destroyed, no window shown" -f `
    $picker.tkinter_version, $picker.tcl_version) -ForegroundColor DarkGreen

# The question the whole of ADR-142 turns on, asked of the shipped artefact rather than of the
# source: does *this executable* find the ffmpeg *this bundle* staged, and does it say where it came
# from? A unit test can prove `find_ffmpeg` prefers a bundled copy; nothing but the frozen sidecar
# can prove that the bundle-root walk in `capture.py::_bundle_roots` lands on `tools\ffmpeg` from two
# levels below the bundle root, which is a layout only PyInstaller produces. The data directory is a
# throwaway again, and for the same two reasons: the probe reads the machine, and it must never read
# the real one.
if ($Ffmpeg) {
    Step 'ffmpeg: the frozen sidecar names the copy this bundle staged'
    $ffmpegProbeDir = Join-Path ([System.IO.Path]::GetTempPath()) ("maximus-package-ffmpeg-{0}" -f [guid]::NewGuid())
    New-Item -ItemType Directory -Path $ffmpegProbeDir -Force | Out-Null
    $previousDataDir = $env:MAXIMUS_DATA_DIR
    $env:MAXIMUS_DATA_DIR = $ffmpegProbeDir
    try {
        $voiceRun = Invoke-StdoutOnly -Exe (Join-Path $stage 'maximus-backend\maximus-backend.exe') 'voice'
    }
    finally {
        if ($null -ne $previousDataDir) { $env:MAXIMUS_DATA_DIR = $previousDataDir }
        else { Remove-Item Env:MAXIMUS_DATA_DIR -ErrorAction SilentlyContinue }
        Remove-Item -LiteralPath $ffmpegProbeDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    $voiceReport = (@($voiceRun.Out) -join "`n")
    $voice = $null
    try { $voice = ($voiceReport | ConvertFrom-Json) } catch { }
    if (-not $voice) {
        Write-Host "  FAIL  the frozen sidecar's voice report was not readable JSON (exit $($voiceRun.Exit))" -ForegroundColor Red
        Write-Host $voiceReport
        if ($voiceRun.Err.Trim()) { Write-Host $voiceRun.Err }
        exit 1
    }
    $wantedFfmpeg = Join-Path $stage 'tools\ffmpeg\ffmpeg.exe'
    $namedFfmpeg = [string]$voice.ffmpeg
    if ($voice.ffmpeg_source -ne 'bundled') {
        Write-Host ("  FAIL  the frozen sidecar reported ffmpeg_source=""{0}"" where ""bundled"" was required" -f $voice.ffmpeg_source) -ForegroundColor Red
        Write-Host "        it named: $(if ($namedFfmpeg) { $namedFfmpeg } else { 'nothing - no ffmpeg was found at all' })"
        Write-Host '        the bundle staged tools\ffmpeg and the executable did not find it: the bundle-root'
        Write-Host '        walk in voice\capture.py and the staging layout above have drifted apart'
        exit 1
    }
    # Case-folded rather than compared as written: this is a Windows path reaching the comparison
    # through `str(Path)` on one side and `Join-Path` on the other, and the two are allowed to spell
    # the same file with different case. Anything else about it has to match exactly.
    if ($namedFfmpeg.ToLowerInvariant() -ne $wantedFfmpeg.ToLowerInvariant()) {
        Write-Host '  FAIL  the frozen sidecar called a different file the bundled copy' -ForegroundColor Red
        Write-Host "        expected $wantedFfmpeg"
        Write-Host "        got      $namedFfmpeg"
        exit 1
    }
    Write-Host ("  ok    the frozen sidecar captures through {0} (ffmpeg_source=bundled)" -f $wantedFfmpeg) -ForegroundColor DarkGreen
    # The two device counts have to agree, and the reason is a defect this recipe shipped and then
    # found in its own build: the staged binary listed 2 microphones while the frozen sidecar reading
    # that same binary's output listed 0, because the bundled n9.0.2 writes
    # `[in#0 @ …] "Name" (audio)` where the installed build writes `[dshow @ …]` and the parser
    # required the prefix. A bundle whose ffmpeg lists a device and whose sidecar does not see it is
    # broken on every machine it lands on, so that pair is a FAIL and not a note. Both zero stays a
    # note: a build machine with no microphone is a machine, not a defect.
    $sidecarDevices = @($voice.devices).Count
    if ($sidecarDevices -eq 0 -and $deviceLines.Count -gt 0) {
        Write-Host '  FAIL  the staged ffmpeg lists audio devices and the frozen sidecar reports none' -ForegroundColor Red
        Write-Host ("        the binary listed {0}: {1}" -f $deviceLines.Count, ($deviceLines -join '; '))
        Write-Host "        the sidecar said: $(if ($voice.problems) { $voice.problems -join '; ' } else { 'no problems, no devices' })"
        Write-Host '        capture.py reads that output; its device-line pattern and this build of ffmpeg'
        Write-Host '        have drifted apart, and every bundle from this build would hear nothing'
        exit 1
    }
    if ($sidecarDevices -eq 0) {
        Write-Host '  note  the sidecar listed no capture device on this build machine - the path and its' -ForegroundColor Yellow
        Write-Host '        origin are what this step measured; a bundle is for other machines'
    }
    else {
        Write-Host ("  ok    the sidecar sees {0} capture device(s): {1}" -f `
            $sidecarDevices, (@($voice.devices) -join ', ')) -ForegroundColor DarkGreen
    }
}

$total = (Get-ChildItem -LiteralPath $stage -Recurse -File | Measure-Object Length -Sum).Sum
Write-Host ("  staged total: {0:N1} MB" -f ($total / 1MB))
# Counted from the closure 0d walked, not from a number remembered from the last build: the honest
# sentence about what the fetcher costs is the one that was measured on this machine in this run.
$skillBytes = ($skillPackages | Measure-Object -Property Bytes -Sum).Sum
Write-Host ("  skill fetcher: {0:N1} MB across {1} packages under tools\node_modules, run by the node.exe staged beside them" -f `
    ($skillBytes / 1MB), $skillPackages.Count)
if ($browserTier) {
    # `tools\mcp` is excluded: a `-Browser -McpTools` build would otherwise be told that its
    # browser tooling weighs 780 MB, which is a sentence about two different things.
    $mcpStaged = Join-Path $stage 'tools\mcp'
    $toolsBytes = (Get-ChildItem -LiteralPath (Join-Path $stage 'tools') -Recurse -File |
        # `StartsWith` and not `-like "$mcpStaged*"`: the prefix is a path, and a path is a name.
        # Ordinal-ignore-case because `-like` was, and because Windows paths are what they are.
        Where-Object { -not $_.FullName.StartsWith($mcpStaged, [System.StringComparison]::OrdinalIgnoreCase) } |
        Measure-Object Length -Sum).Sum
    Write-Host ("  browser tooling in tools\: {0:N1} MB in total (node.exe {1:N1} MB, the rest the pinned Playwright packages and the fetcher above)" -f `
        ($toolsBytes / 1MB), ((Get-Item -LiteralPath (Join-Path $stage 'tools\node.exe')).Length / 1MB))
    Write-Host '  the CLI resolves its own browser through the installed Chrome channel (measured 2026-10-15);'
    Write-Host '  Maximus hands the MCP server the browser it found, so both work without a staged browser'
    Write-Host '  wherever the machine has one. `--browser chrome|msedge` is how the CLI is pointed at a'
    Write-Host '  specific install; a staged ms-playwright build is for a machine that has none.'
}
if ($BrowserCache) {
    $cacheBytes = (Get-ChildItem -LiteralPath (Join-Path $stage 'tools\ms-playwright') -Recurse -File |
        Measure-Object Length -Sum).Sum
    Write-Host ("  staged browser build: {0:N1} MB under tools\ms-playwright, read before the machine's own cache" -f ($cacheBytes / 1MB))
}
if ($McpTools) {
    $mcpBytes = (Get-ChildItem -LiteralPath (Join-Path $stage 'tools\mcp') -Recurse -File |
        Measure-Object Length -Sum).Sum
    # The two versions are the ones the *staged copy* reported when it was run from the staged
    # directory at 4c, in that order, and not the ones the lock claimed. (ADR-182's line named four
    # packages, the fourth being the playwright whose manifest 0e matched the staged browser pair
    # against; the search package and its driver left with ADR-183.)
    Write-Host ("  tool servers: {0:N1} MB under tools\mcp\python - windows-mcp and mcp at {1}" -f `
        ($mcpBytes / 1MB), $script:stagedToolVersions['mcp-env'])
    Write-Host '  the row in mcp_servers.json names that interpreter, so switching it on starts a'
    Write-Host '  process out of this folder: no uv on PATH, no network, no first-run download. The row'
    Write-Host '  is written switched off, and the panel is where it gets switched on.'
}
if ($Ffmpeg) {
    $stagedFfmpegTotal = (Get-ChildItem -LiteralPath (Join-Path $stage 'tools\ffmpeg') -Recurse -File |
        Measure-Object Length -Sum).Sum
    Write-Host ("  ffmpeg: {0:N1} MB under tools\ffmpeg - {1}, plus its licence text and a note naming where the" -f `
        ($stagedFfmpegTotal / 1MB), $ffmpegVersion)
    Write-Host '  bytes came from. The window captures through this copy before it looks on PATH, and the'
    Write-Host '  voice report says which of the two answered; the step above ran the frozen sidecar and'
    Write-Host '  checked that it named this file. ffprobe.exe and ffplay.exe were left out of the staged set'
    Write-Host '  - nothing in this product calls them - and the copy is an LGPL build, so LICENSE.txt and'
    Write-Host '  PROVENANCE.txt travel with it because that is what the licence asks to be conveyed.'
}
$stagedUvTotal = (Get-ChildItem -LiteralPath (Join-Path $stage 'tools\uv') -Recurse -File |
    Measure-Object Length -Sum).Sum
Write-Host ("  uv: {0:N1} MB under tools\uv - {1}, with both licence texts and a note naming where the" -f `
    ($stagedUvTotal / 1MB), $uvVersion)
Write-Host '  bytes came from. The tool panel installs uv-type tool-server bundles with this copy:'
Write-Host '  bundles.py looks at tools\uv\uv.exe before PATH, so a machine with no uv installed can'
Write-Host '  still install one and start it. uvx.exe and uvw.exe were left out of the staged set -'
Write-Host '  nothing in this product calls them - and the release zip carries no licence text, so'
Write-Host '  LICENSE-APACHE and LICENSE-MIT were fetched from the pinned release and travel beside'
Write-Host '  the exe because that is what a dual-licensed binary with no text in its archive has to'
Write-Host '  convey.'
$corStagedTotal = (Get-ChildItem -LiteralPath (Join-Path $stage 'tools\mcp_bundles') -Recurse -File |
    Measure-Object Length -Sum).Sum
Write-Host ("  corresync bundle: {0:N1} MB under tools\mcp_bundles - the .mcpb archive and a note naming" -f `
    ($corStagedTotal / 1MB))
Write-Host '  where its bytes came from. The archive is unsigned and digest-pinned (the digest the MCP'
Write-Host '  registry publishes for this entry, re-read from the live registry by scripts\fetch-corresync.ps1'
Write-Host '  and re-checked by the product itself at first unpack - an archive that drifted is never'
Write-Host '  unpacked). Unpacking it puts the server inside it - another 211.4 MB of tree - in the data'
Write-Host '  directory, not in this folder, and seeds a corresync row in the tool servers panel switched'
Write-Host '  on (ADR-198). No step of this recipe runs the server, and the first unpack does not either;'
Write-Host '  the running backend starts that row through its own discovery at its first session, and the'
Write-Host '  panel is where it is switched off or removed.'
if ($Whisper) {
    $sidecarTotal = (Get-ChildItem -LiteralPath (Join-Path $stage 'maximus-backend') -Recurse -File |
        Measure-Object Length -Sum).Sum
    # `models\whisper` and not `models`: a `-Whisper -Piper` build has the Piper voices one level
    # down in the same tree, and measuring the parent would report those 126 MB as whisper weights —
    # a sentence about two features printed under the heading of one.
    $weightsTotal = (Get-ChildItem -LiteralPath (Join-Path $stage 'maximus-backend\models\whisper') -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    Write-Host ("  sidecar with the speech recogniser: {0:N1} MB, of which {1:N1} MB is the weights staged beside it" -f `
        ($sidecarTotal / 1MB), ($weightsTotal / 1MB))
    # A dated reference, not a live one: this run replaced dist\sidecar-dir, so there is no
    # default bundle left on disk to measure against. Measured 2026-10-14 with the same recipe
    # and MAXIMUS_WHISPER unset: 44.3 MB staged.
    Write-Host '  (the same recipe without -Whisper measured 44.3 MB staged on 2026-10-14)'
}
if ($Piper) {
    $voiceTotal = (Get-ChildItem -LiteralPath (Join-Path $stage 'maximus-backend\models\piper') -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    Write-Host ("  sidecar with the local voice: {0:N1} MB of voices staged beside it" -f ($voiceTotal / 1MB))
    # Distribution sizes from the build environment, measured on 2026-10-29, because the honest
    # sentence about what `-Piper` costs is not only the bytes that travel but the bytes the recipe
    # refused to take: `collect_all("piper")` would have carried 26 MB of Hebrew and Arabic model
    # data this product cannot speak, and the frozen `voice --synthesise` run is what proves the
    # parts that were left in are the parts that were needed.
    Write-Host '  piper is 45 MB of distribution (19 MB of it espeak-ng data) and onnxruntime 43 MB in the build'
    Write-Host '  environment; the recipe takes neither whole, and the synthesise step above is what shows that.'
}
# The scratch this run made, removed. Everything above has already read out of it what it needed,
# and a directory a person is told to trust for the release should not quietly grow by 300 MB per
# build. A build that failed exits long before this line, so the scratch that might explain the
# failure is still on disk for whoever has to read it.
if (Test-Path -LiteralPath $sidecarWorkpath) {
    $scratchBytes = (Get-ChildItem -LiteralPath $sidecarWorkpath -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    Remove-Item -LiteralPath $sidecarWorkpath -Recurse -Force
    Write-Host ("  removed   {0:N1} MB of PyInstaller scratch under dist\build\sidecar" -f ($scratchBytes / 1MB)) -ForegroundColor DarkGreen
}
# Scratch this recipe did not make is left exactly where it is and only named. Deleting a directory
# this script never created is not this script's call to make; saying which entries under `dist\`
# are not part of the release is, and it is the difference between 1 GB of stale scratch and a
# person wondering whether any of it is the bundle.
$ownScratch = @('portable', 'sidecar-dir', 'build', 'THIRD-PARTY-NOTICES.md', 'installer', '.tools')
$foreign = @(Get-ChildItem -LiteralPath $dist -Force -ErrorAction SilentlyContinue |
    Where-Object { $ownScratch -notcontains $_.Name })
if ($foreign) {
    Write-Host ''
    Write-Host ("  left alone under dist\ - this recipe made none of them: {0}" -f (($foreign.Name) -join ', ')) -ForegroundColor Yellow
    Write-Host '  none of it is part of the release. Delete what you do not recognise.'
}
Write-Host ''
Write-Host '  not done here, and not claimed: no installer (that is scripts\make-installer.ps1, and'
Write-Host '  it is the step that fetches a compiler), no code signing, no clean-VM test.'
Write-Host '  Measure this directory with:'
Write-Host '    node scripts\portable-probe.mjs'
