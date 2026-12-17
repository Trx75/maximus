<#
.SYNOPSIS
    Builds a Windows installer around the portable release that scripts\package.ps1 staged.

.DESCRIPTION
    One artefact: dist\installer\Maximus-<version>-x64-setup.exe, an NSIS setup program whose
    payload is `dist\portable\Maximus` file for file - the directory
    `scripts\portable-probe.mjs` measures. It installs per-user under
    `%LOCALAPPDATA%\Programs\Maximus`, puts three shortcuts in the Start Menu, registers itself in
    Add/Remove Programs, and its uninstaller removes the program directory and nothing else.

    Why not Tauri's own NSIS target (`npm run tauri -- build --config
    src-tauri\tauri.bundle.json`, the command `package.ps1` names)? Because its payload is
    `dist\sidecar-dir\maximus-backend` plus the notices file, and it recompiles the shell on the
    way. That installer would ship bytes the probe never measured, and it would carry no `tools\`,
    no `readme.txt` and no `start.ps1`. Wrapping the staged directory keeps one payload and one
    measurement: whatever the probe reports about the staged directory, the installed copy is
    those same bytes. The count is not written here on purpose - it moves every time a check is
    added, and a stale number in a docstring is a claim nobody re-measured.

    What this script does, and what it refuses to do:

      - It fetches the NSIS compiler, pinned, and verifies it. `package.ps1` will not start a
        network fetch and says so; this script is where that fetch lives, because an installer
        cannot be built without a compiler. The fetch is `winget download` of a named version,
        which checks the file against the hash in Microsoft's own manifest; this script then
        re-computes the SHA-256 and compares it to the value below, and refuses on a mismatch.
        The compiler is unpacked into `dist\.tools\nsis-<version>` - its own directory, never
        installed, nothing written to the registry or to Program Files.
      - It checks the payload for the local voice, in both of its halves. Every recipe of
        `package.ps1` stages the engine and the two voices the product names (2026-10-30), so a
        payload holding a `.onnx` with no `.onnx.json` beside it is a copy that lost a file rather
        than a build that chose silence, and it is refused here: the weights arrive, the loader
        cannot read the sample rate or the phoneme map, and the installed copy speaks nothing. A
        payload with no voice at all is a `-NoPiper` build — reported, not refused, because the
        window will then answer in writing until someone fetches the pair or chooses "system".
      - It does not sign the result. An unsigned setup exe is reported as unsigned.
      - It does not run the installer. Measuring an install is a separate step, and the probe is
        what does it: `node scripts\portable-probe.mjs <the installed directory>`.
      - It does not touch the staged directory. The payload is read, never written.

.PARAMETER Stage
    The staged directory to wrap. Defaults to dist\portable\Maximus.

.PARAMETER OutDir
    Where the setup exe goes. Defaults to dist\installer.
#>
[CmdletBinding()]
param(
    [string]$Stage,
    [string]$OutDir
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

# --- the pinned toolchain ---------------------------------------------------------------
# Version and hash are not free. A floating compiler version means the setup exe nobody tested
# is the one that ships. The hash is the `InstallerSha256` of NSIS.NSIS 3.10 in the winget-pkgs
# manifest, re-computed here after the download rather than trusted from it.
$NsisVersion = '3.10'
$NsisSha256  = '4313d352e0dafd1f22b6517126a655cae3b444fa758d2845eddfbe72f24f7bdd'
$NsisUrl     = 'https://prdownloads.sourceforge.net/nsis/nsis-3.10-setup.exe?download'
$toolsDir    = Join-Path $root 'dist\.tools'
$nsisDir     = Join-Path $toolsDir "nsis-$NsisVersion"
$makensis    = Join-Path $nsisDir 'makensis.exe'

if (-not $Stage)  { $Stage  = Join-Path $root 'dist\portable\Maximus' }
if (-not $OutDir) { $OutDir = Join-Path $root 'dist\installer' }

function Step($m)  { Write-Host "`n== $m" -ForegroundColor Cyan }
function Ok($m)    { Write-Host "  ok      $m" -ForegroundColor Green }
function Warn($m)  { Write-Host "  warn    $m" -ForegroundColor Yellow }
function Fail($m)  { Write-Host "  FAIL    $m" -ForegroundColor Red }

# --- pre-flight -------------------------------------------------------------------------
Step 'pre-flight'
if (-not (Test-Path $Stage)) {
    Fail "no staged directory at $Stage"
    Write-Host '  stage one first:  pwsh -File scripts\package.ps1 -Browser'
    Write-Host '  (every build carries the local voice, the local recogniser and its own ffmpeg;'
    Write-Host '  -NoPiper, -NoWhisper and -NoFfmpeg are what leave each of them out)'
    exit 1
}
# `LICENSE` and the help folder are named because `package.ps1` stages both on every build and
# neither is a loss anyone notices afterwards: an installed copy with no help folder stops drawing
# the Help button, and one with no `LICENSE` states no terms for the code it just installed. The
# licence page this setup program shows is read from the *repository*'s `LICENSE`, not the payload's,
# so a payload that lost its copy would still install with a licence page — which is how such a loss
# stays invisible.
# The shipped `.mcpb` pair (ADR-159) is on the list because a setup program that wrapped a payload
# missing it would install a build whose first start silently seeds no corresync row: the backend
# treats "no archive at the pinned address" as the dev-checkout case and says nothing. package.ps1
# refuses that payload itself, so this is the second gate over the same fact, which is the point of
# a second gate.
$mustHave = @('maximus.exe', 'maximus-backend\maximus-backend.exe', 'start.ps1', 'readme.txt',
              'THIRD-PARTY-NOTICES.md', 'LICENSE', 'build-info.json',
              'maximus-backend\help\index.html',
              'tools\mcp_bundles\corresync_0.9.4.mcpb', 'tools\mcp_bundles\PROVENANCE.txt')
$missing = @($mustHave | Where-Object { -not (Test-Path (Join-Path $Stage $_)) })
if ($missing) {
    Fail "the staged directory is missing: $($missing -join ', ')"
    Write-Host '  this wraps a release; it does not repair one. Re-run scripts\package.ps1.'
    exit 1
}
Ok "$($mustHave.Count) expected artefacts present in $Stage"

# The tiers are checked in pairs, because a payload can lose half of one and still look like a
# release. `tools\mcp\python` is the environment the shipped tool-server row names (ADR-095;
# ADR-183 retired the second row this tier used to carry a wrapper for):
# with the interpreter present and a wrapper gone, the panel still paints a row that starts, the
# folder's own `.cmd` does not, and nothing between here and the person notices.
#
# Each anchor is that tier's own entry point, never `tools\node.exe`. The recipe stages node.exe and
# the skill fetcher on *every* build - the fetcher runs the skill search behind no switch - so an
# anchor read off node.exe would call a plain no-flag build a half-built browser bundle and refuse
# a release that is exactly what `package.ps1` means to produce. These are the same paths
# `start.ps1`, `portable-probe.mjs` and the recipe's own artefact list look at. A tier that is
# simply absent is not a failure - it was a build flag - so it is reported as absent, not refused.
$tiers = @()
foreach ($tier in @(
    @{ name = 'skill fetcher'; anchor = 'tools\node_modules\skills\bin\cli.mjs';
       parts = @('skills.cmd') },
    @{ name = 'browser tooling'; anchor = 'tools\node_modules\@playwright\mcp\cli.js';
       parts = @('playwright-mcp.cmd', 'playwright-cli.cmd') },
    @{ name = 'tool servers'; anchor = 'tools\mcp\python\python.exe';
       parts = @('windows-mcp.cmd') },
    # The microphone's ffmpeg (ADR-142), with the two files that make the copy conveyable rather
    # than decorative: the staged build is LGPL, so an installer carrying the exe and seven DLLs and
    # losing the licence text would be distributing a library without the terms it comes under. The
    # DLLs are the bulk of the payload — 155 MB of it — and a set that arrived with six of seven does
    # not look short in a listing.
    @{ name = 'ffmpeg'; anchor = 'tools\ffmpeg\ffmpeg.exe';
       parts = @('ffmpeg\LICENSE.txt', 'ffmpeg\PROVENANCE.txt') })) {
    if (-not (Test-Path (Join-Path $Stage $tier.anchor))) { continue }
    $tiers += $tier.name
    $gone = @($tier.parts | Where-Object { -not (Test-Path (Join-Path $Stage ("tools\" + $_))) })
    if ($gone) {
        Fail "$($tier.name) is in the payload but tools\$($gone -join ', tools\') is not"
        Write-Host '  half a tier is not a release. Re-run scripts\package.ps1 - it refuses this itself.'
        exit 1
    }
}
if ($tiers.Count) { Ok ("payload carries: " + ($tiers -join ' + ')) } else { Warn 'payload carries no optional tier' }

# ffmpeg is a tier and it is not a tier like the other three. Those are features, and a person who
# never opens the browser tools or the skill index is not harmed by a build that left them out. A
# payload with no ffmpeg is the ADR-084 risk put back onto the machine this setup program installs
# onto: a microphone that stays dead, with its only explanation a sentence in a log inside a data
# directory. `-NoFfmpeg` is a legitimate build — a machine with no network cannot fill
# dist\.tools\ffmpeg — so this is a warning and not a refusal, and it is said out loud here rather
# than left for whoever installs it to discover at the first dictation.
$ffmpegDir = Join-Path $Stage 'tools\ffmpeg'
if (Test-Path (Join-Path $ffmpegDir 'ffmpeg.exe')) {
    $ffmpegBytes = (Get-ChildItem $ffmpegDir -Recurse -File | Measure-Object Length -Sum).Sum
    # Asked, not assumed. The old line printed `Ok` around a staged copy that answered nothing
    # at all - "the staged copy printed no version" was a warning hidden inside a green line,
    # and a truncated or loader-refused ffmpeg.exe answers nothing. A payload that *ships* a
    # broken ffmpeg is not the `-NoFfmpeg` case the paragraph above forgives: it is that risk
    # plus a directory listing that says the opposite. Same standard as the tier check above.
    $ffmpegExit = 1
    $ffmpegBanner = @()
    try {
        $ffmpegOut = & (Join-Path $ffmpegDir 'ffmpeg.exe') -hide_banner -version 2>&1
        $ffmpegExit = $LASTEXITCODE
        $ffmpegBanner = @($ffmpegOut | Where-Object { $_ -like 'ffmpeg version*' } | Select-Object -First 1)
    }
    catch { $ffmpegExit = -1 }
    if ($ffmpegExit -ne 0 -or -not $ffmpegBanner) {
        Fail ("the payload's own tools\ffmpeg\ffmpeg.exe did not answer -version (exit $ffmpegExit)" +
            ' - it is staged but does not run, and a microphone that finds it cannot use it')
        Write-Host '  half a tier is not a release. Re-run scripts\package.ps1 (its ffmpeg probe runs the staged copy too).'
        exit 1
    }
    # [0] is not decoration: `$ffmpegBanner` is an array (the `-First 1` keeps it one even for a
    # single match), and `--f` expanded the ARRAY, so the first run of this line printed
    # `... - System.Object[], and the microphone...` — a measured fact narrated in the wrong
    # type. The condition above wants the array's truthiness; this line wants its string.
    Ok (('ffmpeg: the payload carries its own copy ({0:N1} MB under tools\ffmpeg) - {1}, and the ' +
        'microphone needs no ffmpeg installed on this machine') -f ($ffmpegBytes / 1MB), $ffmpegBanner[0])
}
else {
    Warn ('no tools\ffmpeg in the payload - this was built with -NoFfmpeg: the microphone needs an ' +
        'ffmpeg on the machine it installs onto, and until one is on PATH or named in [voice] ' +
        'ffmpeg_path the window reports the microphone unavailable instead of listening to nothing')
}

# The voice, checked by glob rather than by name: this script does not run the backend, and the two
# names live in `maximus\voice\tts_piper.py`. What is checked is the pair and the engine's own data,
# because the three of them arrive from one recipe and a payload that lost one of them is a copy that
# lost a file — and every one of those three failures looks fine in a directory listing.
$voiceDir = Join-Path $Stage 'maximus-backend\models\piper'
$engineDir = Join-Path $Stage 'maximus-backend\_internal\piper'
$weights = @(Get-ChildItem $voiceDir -Filter '*.onnx' -File -ErrorAction SilentlyContinue)
if (-not $weights) {
    Warn ("no voice file under $voiceDir - this payload was built with -NoPiper: the installed window " +
        'answers in writing until someone runs scripts\fetch-piper-voices.py or chooses "system"')
}
else {
    $half = @($weights | Where-Object { -not (Test-Path ($_.FullName + '.json')) })
    if ($half) {
        Fail "the payload carries $(($half | ForEach-Object Name) -join ', ') with no .onnx.json beside it"
        Write-Host '  half a voice is not a release. Re-run scripts\package.ps1 - it refuses this itself.'
        exit 1
    }
    # The engine without its data is the same failure one directory over: `import piper` succeeds and
    # `PiperVoice.load` succeeds, and the first sentence is where espeak-ng is missed.
    foreach ($part in @('espeakbridge.pyd', 'espeak-ng-data')) {
        if (-not (Test-Path (Join-Path $engineDir $part))) {
            Fail "the payload has voices but no maximus-backend\_internal\piper\$part"
            Write-Host '  the engine would load and die on the first sentence. Re-run scripts\package.ps1.'
            exit 1
        }
    }
    $voiceBytes = (Get-ChildItem $voiceDir -Recurse -File | Measure-Object Length -Sum).Sum
    $engineBytes = (Get-ChildItem $engineDir -Recurse -File | Measure-Object Length -Sum).Sum
    # The whole string inside the parentheses, because `-f` binds to the right-hand operand of `+`:
    # a format string split across lines and left unparenthesised formats only its last fragment.
    # The first version of this line did exactly that: the log read `({0:N1} MB)` in the first
    # fragment and a correct number in the second, which is the shape of the trap — half the
    # message formats and the other half is a literal, and nothing about the run fails.
    Ok (('voice: {0} voice(s) beside the sidecar ({1:N1} MB) and the engine under ' +
        '_internal\piper ({2:N1} MB)') -f $weights.Count, ($voiceBytes / 1MB), ($engineBytes / 1MB))
}

# The recogniser, in the same shape as the voice above and for the same reason. `model.bin` is the
# largest file in this payload after the sidecar itself, and a snapshot that arrived with three of its
# four files is worse than one that did not travel at all: `WhisperModel(..., local_files_only=True)`
# wants `config.json` to build the CTranslate2 model and `vocabulary.txt` to decode a token id, so the
# load succeeds and the first utterance is where it dies. `package.ps1` refuses to stage that; this is
# the second pair of eyes, because the payload is the thing a person actually installs.
$asrRoot = Join-Path $Stage 'maximus-backend\models\whisper'
$snapshots = @(Get-ChildItem $asrRoot -Recurse -Directory -Filter 'snapshots' -ErrorAction SilentlyContinue |
    ForEach-Object { @(Get-ChildItem $_.FullName -Directory -ErrorAction SilentlyContinue) } |
    Where-Object { $_ })
if (-not $snapshots) {
    Warn ('no Whisper weights in the payload - this was built with -NoWhisper: the installed window ' +
        'hears through whatever recogniser Windows offers, and the way to finish it is the folder ' +
        'voice.whisper.fetch_hint names, copied into one of the two directories models_roots searches')
}
else {
    $short = @()
    foreach ($snap in $snapshots) {
        foreach ($part in @('model.bin', 'config.json', 'tokenizer.json', 'vocabulary.txt')) {
            if (-not (Test-Path (Join-Path $snap.FullName $part))) { $short += "$($snap.Name)\$part" }
        }
    }
    if ($short) {
        Fail "a Whisper snapshot in the payload has no $(($short | Select-Object -First 4) -join ', ')"
        Write-Host '  it would load and fail on the first utterance. Re-run scripts\package.ps1.'
        exit 1
    }
    $asrBytes = (Get-ChildItem $asrRoot -Recurse -File | Measure-Object Length -Sum).Sum
    # The size is read out of the cache directory name (`models--Systran--faster-whisper-base`) rather
    # than assumed from the setting, because the payload can carry more than one and the default
    # `[voice] whisper_model` picks only one of them.
    $sizes = @($snapshots | ForEach-Object { $_.Parent.Parent.Name -replace '^models--.*--', '' } |
        Sort-Object -Unique)
    Ok (('recogniser: {0} Whisper snapshot(s) in the payload ({1:N1} MB): {2} - the installed window ' +
        'needs no model download') -f $snapshots.Count, ($asrBytes / 1MB), ($sizes -join ', '))
}

# The retrieval payload (ADR-164), in the same shape as the two above and with the same split:
# absent is a build flag and is reported as absent, present-and-short is a refusal. The short case is
# worth refusing here rather than leaving to the first index because a Hugging Face cache missing its
# `refs` or its `.onnx` looks staged in a listing and answers "the model is not here" at load time —
# the one sentence a bundle that is carrying 131 MB of model must never give. The graph is found by
# glob, not by name: the folder is named for the Hugging Face repository, and the pinned quantized
# registry entry caches under the unquantized spelling, so a name written here would look in a
# directory that cannot exist.
$ragRoot = Join-Path $Stage 'maximus-backend\models\rag'
$ragSnapshots = @(Get-ChildItem $ragRoot -Recurse -Directory -Filter 'snapshots' -ErrorAction SilentlyContinue |
    ForEach-Object { @(Get-ChildItem $_.FullName -Directory -ErrorAction SilentlyContinue) } |
    Where-Object { $_ })
$ragGraphs = @(Get-ChildItem $ragRoot -Recurse -File -Filter '*.onnx' -ErrorAction SilentlyContinue)
if (-not $ragSnapshots -or -not $ragGraphs) {
    Warn ('no embedder weights in the payload - this was built with -NoRag: document retrieval is not ' +
        'available in the installed build at all, and an installed machine has no uv with which to ' +
        'install the extra afterwards. The way to finish such a build is scripts\fetch-embedder-model.py ' +
        'and then package.ps1 without -NoRag')
}
else {
    $ragShort = @()
    foreach ($repo in @(Get-ChildItem $ragRoot -Directory -Filter 'models--*' -ErrorAction SilentlyContinue)) {
        if (-not (Test-Path (Join-Path $repo.FullName 'refs'))) { $ragShort += "$($repo.Name)\refs" }
    }
    if ($ragShort) {
        Fail "an embedder cache in the payload has no $(($ragShort | Select-Object -First 3) -join ', ')"
        Write-Host '  without refs the loader cannot resolve which snapshot is current and reports the weights it is carrying as absent. Re-run scripts\package.ps1.'
        exit 1
    }
    $ragBytes = (Get-ChildItem $ragRoot -Recurse -File | Measure-Object Length -Sum).Sum
    $ragNames = @($ragSnapshots | ForEach-Object { $_.Parent.Parent.Name -replace '^models--', '' } |
        Sort-Object -Unique)
    Ok (('retrieval: {0} embedder snapshot(s) beside the sidecar, {1} ONNX graph(s), {2:N1} MB: {3} - ' +
        'the installed window embeds on this machine''s own CPU, with no download') -f `
        $ragSnapshots.Count, $ragGraphs.Count, ($ragBytes / 1MB), ($ragNames -join ', '))
}

# What the payload was built from, printed rather than assumed. A dirty build is not a reason to
# refuse - the probe measures the bytes, not the git state - but whoever installs this is entitled
# to know which tree they are getting.
$buildInfo = Get-Content (Join-Path $Stage 'build-info.json') -Raw | ConvertFrom-Json
$provenance = "payload built from commit $($buildInfo.commit) at $($buildInfo.built_at)"
if ($buildInfo.dirty) { $provenance += ' - the working tree was dirty at build time' }
Ok $provenance

$conf = Get-Content (Join-Path $root 'app\src-tauri\tauri.conf.json') -Raw | ConvertFrom-Json
$version = $conf.version
$productName = $conf.productName
Ok "version $version from app\src-tauri\tauri.conf.json, identifier $($conf.identifier)"

# The payload's own version against the label this setup program is about to write. The
# installer takes ${VERSION} from `tauri.conf.json`; the payload carries a backend that
# answers every handshake with its own `__version__`. `package.ps1` proves the five stamps
# agree *at build time*, but a stale `dist` sits outside that proof: wrap a 0.2.0 label
# around a payload staged before the bump and ARP would read 0.2.0 while the window reports
# 0.1.0. `package.ps1` now stamps the version beside the sidecar it built; a payload older
# than that rule carries no version field, and the honest sentence then is "cannot be
# cross-checked", not a pass.
if ($buildInfo.version) {
    if ($buildInfo.version -ne $version) {
        Fail "the payload was staged from a tree stamped version $($buildInfo.version), but $version is the label this installer would write"
        Write-Host '  the staged dist predates the version stamps. Re-run scripts\package.ps1, then wrap again.'
        exit 1
    }
    Ok "the payload's own build-info.json stamps version $($buildInfo.version) - the same number the label will carry"
}
else {
    Warn 'the staged payload predates version stamping in build-info.json - its version cannot be cross-checked against the label'
}

$stagedBytes = (Get-ChildItem $Stage -Recurse -File | Measure-Object Length -Sum).Sum
$fileCount = (Get-ChildItem $Stage -Recurse -File).Count
Ok ("payload: {0:N1} MB in {1} files" -f ($stagedBytes / 1MB), $fileCount)

# --- the compiler -----------------------------------------------------------------------
Step "compiler: NSIS $NsisVersion"
if (-not (Test-Path $makensis)) {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    $sevenZip = 'C:\Program Files\7-Zip\7z.exe'
    if (-not $winget) {
        Fail 'winget is not on this machine, and it is how this script fetches a verified compiler'
        Write-Host "  or place makensis.exe for NSIS $NsisVersion at $makensis yourself and re-run"
        exit 1
    }
    if (-not (Test-Path $sevenZip)) {
        Fail "no 7-Zip at $sevenZip to unpack the installer without installing it"
        Write-Host '  this script will not install NSIS system-wide; it unpacks it into dist\.tools'
        exit 1
    }
    $dlDir = Join-Path $toolsDir 'download'
    # Empty, always. A hash mismatch below leaves this directory behind on purpose (see the note
    # there), and a stale bad file in it would be the one `Get-ChildItem | Select -First 1` hashes
    # on the next run - a refusal that names a file this run never fetched.
    if (Test-Path $dlDir) { Remove-Item $dlDir -Recurse -Force }
    New-Item -ItemType Directory -Force $dlDir | Out-Null
    Write-Host "  fetching $NsisUrl"
    # `download` is the verb, and it is load-bearing: without it winget runs `install`, which does
    # not take `-d` and would put NSIS in Program Files - the one thing this script exists not to do.
    & $winget.Source download --id NSIS.NSIS --version $NsisVersion -d $dlDir `
        --accept-package-agreements --accept-source-agreements --disable-interactivity
    if ($LASTEXITCODE -ne 0) { Fail "winget download failed (exit $LASTEXITCODE)"; exit 1 }
    $setup = Get-ChildItem $dlDir -Filter '*.exe' | Select-Object -First 1
    if (-not $setup) { Fail 'winget downloaded no installer'; exit 1 }
    $hash = (Get-FileHash $setup.FullName -Algorithm SHA256).Hash.ToLower()
    if ($hash -ne $NsisSha256) {
        Fail "the downloaded compiler does not match the pinned hash"
        Write-Host "  expected $NsisSha256"
        Write-Host "  got      $hash"
        Write-Host "  nothing was unpacked, and $dlDir is left in place so the bytes can be looked at."
        Write-Host '  If the pinned version is genuinely stale, change it here on purpose.'
        exit 1
    }
    Ok "sha256 $hash matches the pinned value"
    # The NSIS setup program is itself an NSIS archive, so it unpacks without running: no registry
    # keys, no Program Files, no uninstall entry for a build tool that only this script uses.
    New-Item -ItemType Directory -Force $nsisDir | Out-Null
    & $sevenZip x "-o$nsisDir" $setup.FullName -y | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "7z x failed (exit $LASTEXITCODE)"; exit 1 }
    Remove-Item $dlDir -Recurse -Force
}
if (-not (Test-Path $makensis)) { Fail "makensis.exe is not at $makensis after unpacking"; exit 1 }
# Asked what it is, and compared to the pin. The step header already names $NsisVersion, so an
# unchecked `/VERSION` was a label, not a measurement: a makensis that does not run answered
# empty and the Ok line printed `makensis  at ...`, and a compiler of a different version at
# that path would have been labelled the pinned one. The pinned hash above covers the *fetched*
# bytes; this covers whatever is sitting at $makensis when a run skips the fetch.
$nsisVer = ''
$nsisVerExit = 1
try { $nsisVer = ((& $makensis /VERSION) -join '').Trim(); $nsisVerExit = $LASTEXITCODE } catch { }
if ($nsisVerExit -ne 0) { Fail "makensis /VERSION exited $nsisVerExit - the compiler at $makensis does not run"; exit 1 }
# makensis prints its own version with a leading `v` ("v3.10"); the pin is the bare number.
if (($nsisVer -replace '^v', '') -ne $NsisVersion) {
    Fail "the compiler at $makensis reports NSIS $nsisVer, this script pins $NsisVersion"
    Write-Host "  delete dist\.tools\nsis-$NsisVersion and re-run to fetch the pinned one, or change the pin on purpose."
    exit 1
}
Ok "makensis $nsisVer at $makensis (unpacked, not installed)"

# --- build ------------------------------------------------------------------------------
Step 'build'
New-Item -ItemType Directory -Force $OutDir | Out-Null
$outFile = Join-Path $OutDir "Maximus-$version-x64-setup.exe"
$estimatedKb = [int][math]::Round($stagedBytes / 1KB)
$icon = Join-Path $root 'app\src-tauri\icons\icon.ico'
if (-not (Test-Path $icon)) { Fail "no icon at $icon"; exit 1 }
# The licence the setup program shows as a page. Guarded like the icon: since ADR-103 the tree
# states terms, and an installer script that silently built a no-licence page because the file
# moved would be repeating the defect this replaces.
$licence = Join-Path $root 'LICENSE'
if (-not (Test-Path $licence)) { Fail "no LICENSE at $licence - the tree must state its terms"; exit 1 }

# makensis is invoked by absolute path with the script passed as an argument, and the working
# directory stays at the repository root: a downloaded compiler is not a directory to execute from.
& $makensis "/DSTAGE=$Stage" "/DVERSION=$version" "/DOUTFILE=$outFile" "/DESTIMATED_KB=$estimatedKb" `
    "/DICON=$icon" "/DLICENSE=$licence" (Join-Path $PSScriptRoot 'installer.nsi')
if ($LASTEXITCODE -ne 0) { Fail "makensis exited $LASTEXITCODE"; exit 2 }
if (-not (Test-Path $outFile)) { Fail "makensis exited 0 and produced no $outFile"; exit 2 }

$setupBytes = (Get-Item $outFile).Length
$setupHash = (Get-FileHash $outFile -Algorithm SHA256).Hash.ToLower()
Ok ("produced {0}  -  {1:N1} MB" -f (Split-Path $outFile -Leaf), ($setupBytes / 1MB))
Write-Host "  sha256  $setupHash"
Write-Host ("  payload {0:N1} MB compressed to {1:N1} MB ({2:P0})" -f
    ($stagedBytes / 1MB), ($setupBytes / 1MB), ($setupBytes / $stagedBytes))

Step 'not done, and not claimed'
Write-Host '  the setup exe is UNSIGNED. Nothing here signs it, and SmartScreen will say so on a'
Write-Host '  machine that has never seen this file before.'
Write-Host '  this script did not run the installer. Measure it:'
Write-Host ('    "' + $outFile + '" /S /D=<a throwaway directory>')
Write-Host '    node scripts\portable-probe.mjs <that directory>'
Write-Host '  an NSIS setup exe is a GUI process: a PowerShell caller must wait for it (Start-Process'
Write-Host '  -Wait), and the uninstaller re-executes itself from %TEMP% as Un.exe, so even -Wait'
Write-Host '  returns before the tree is gone - assert about the directory, not the exit code.'
Write-Host '  a setup that refuses because the program is running exits 3; the uninstaller cannot'
Write-Host '  report anything (NSIS returns 0 whatever the script sets), so assert that the install'
Write-Host '  directory is still there. scripts\lockprobe.nsi is the measurement behind that rule.'
Write-Host '  NSIS itself is a build tool, not payload: the installed program carries none of it,'
Write-Host '  though the setup exe embeds its runtime. That is named in LICENSES.md, under'
Write-Host '  "Not covered by this file, on purpose".'
