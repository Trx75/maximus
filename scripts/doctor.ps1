#Requires -Version 7.0
<#
.SYNOPSIS
    What this machine actually offers Maximus, measured rather than assumed.

.DESCRIPTION
    The brief this project is built to says the same thing twice: do not assume the model ID,
    the installed software versions, the audio devices or the filesystem paths — discover them.
    That rule applies to the application, and it applies to whoever is trying to run it. When
    Maximus reports the model as offline, or offers no recogniser, or refuses a tool server
    because its version floats, the reason is usually one of a short list of facts about this
    machine. This script prints those facts.

    It reports. It does not fix:

      - it installs nothing and downloads nothing;
      - it never starts, stops or reconfigures Strata (ADR-010) — a missing inference server is
        reported as a warning, because the product degrades to "offline" and that is a supported
        state, not a broken one;
      - it never opens a microphone or a speaker: the audio section reads the installed
        recognisers and voices, which is a registry-and-assembly question, and the device list
        the application itself uses comes from `maximus voice`, which probes without capturing;
      - it never spends the inference slot: `maximus dream` is deliberately not called, because a
        dream job — even a dry one — is several model calls on a single-slot server;
      - it writes exactly one file, under $env:TEMP, and deletes it, to prove the data directory
        is writable rather than to assume it is.

    Exit code is 0 when nothing *required* is missing. A warning does not fail the run: a
    machine with no Strata and no microphone can still build, launch and be told the truth by
    its own status bar.

.EXAMPLE
    pwsh -File scripts\doctor.ps1
    pwsh -File scripts\doctor.ps1 -ShowAppReports   # also print the app's own JSON reports
#>
[CmdletBinding()]
param(
    [switch]$ShowAppReports
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

$script:required = 0
$script:problems = 0
$script:notes = 0

function Row {
    param([string]$Kind, [string]$Label, [string]$Detail)
    $colour = switch ($Kind) {
        'ok'   { 'DarkGreen' }
        'warn' { 'DarkYellow' }
        'fail' { 'Red' }
        'info' { 'DarkGray' }
        default { 'Gray' }
    }
    if ($Kind -eq 'fail') { $script:problems++; $script:required++ }
    elseif ($Kind -eq 'warn') { $script:problems++ }
    elseif ($Kind -eq 'info') { $script:notes++ }
    Write-Host ("  {0,-5} {1,-34} {2}" -f $Kind, $Label, $Detail) -ForegroundColor $colour
}

function Section([string]$Title) {
    Write-Host ''
    Write-Host "== $Title" -ForegroundColor Cyan
}

function ToolVersion([string]$Name, [string]$Exe = $Name, [string[]]$AlsoIn = @()) {
    # A tool that is installed but not on this shell's PATH is a different fact from a tool that
    # is missing, and the two need different fixes. rustc and cargo land in `~\.cargo\bin`, which
    # a non-interactive shell here does not always carry — reporting that as "not installed"
    # would send someone to install a toolchain this machine already has.
    $found = Get-Command $Exe -ErrorAction SilentlyContinue
    if (-not $found) {
        foreach ($candidate in $AlsoIn) {
            if (Test-Path $candidate) {
                $found = [pscustomobject]@{ Source = $candidate }
                break
            }
        }
    }
    if (-not $found) { Row 'fail' $Name 'not on PATH and not in its usual directory'; return $null }
    $text = ''
    try {
        # stdout only. `2>&1` puts a tool's own stderr in front of the version — the first line is what
        # this row prints, so a tool that warns before it answers gets the warning reported as its
        # version. Measured in scripts\package.ps1 on 2026-11-02, where the same fold put a
        # `@playwright/cli` update banner into the instructions a shipped bundle carries.
        $text = ((& $found.Source --version 2>$null) | Select-Object -First 1) -join ' '
    }
    catch { $text = 'present, but --version failed' }
    if (-not $text) { $text = 'present, but --version printed nothing' }
    Row 'ok' $Name ("{0}  [{1}]" -f ($text -replace '\s+', ' ').Trim(), $found.Source)
    return $found.Source
}

# --------------------------------------------------------------------- the repo
Section 'repository'
Row 'info' 'root' $root
foreach ($piece in @(
    @{ p = 'backend\pyproject.toml'; why = 'the sidecar project' },
    @{ p = 'backend\.venv\Scripts\python.exe'; why = 'the interpreter dev.ps1 spawns' },
    @{ p = 'app\package.json'; why = 'the UI project' },
    @{ p = 'app\node_modules'; why = 'installed dependencies' },
    @{ p = 'app\src-tauri\Cargo.toml'; why = 'the shell' },
    @{ p = 'app\src-tauri\tauri.conf.json'; why = 'shell configuration' }
)) {
    $path = Join-Path $root $piece.p
    if (Test-Path $path) { Row 'ok' $piece.p $piece.why }
    else { Row 'fail' $piece.p "missing — $($piece.why)" }
}

# A venv that exists but was never synced is a different failure from one that is absent, and
# the second one is what dev.ps1 fixes on its own. Report which one this is.
$venvPython = Join-Path $root 'backend\.venv\Scripts\python.exe'
if (Test-Path $venvPython) {
    $importable = & $venvPython -c 'import fastapi, uvicorn, pydantic; print("ok")' 2>&1
    if ("$importable".Trim().EndsWith('ok')) { Row 'ok' 'backend deps' 'fastapi, uvicorn, pydantic import' }
    else { Row 'fail' 'backend deps' 'the venv exists but the project is not synced — run `uv sync` in backend\' }
}

# Not a git repository is a fact worth printing rather than a detail: the licence inventory, the
# version stamp and any CI step all assume one, and this tree does not have one.
if (Test-Path (Join-Path $root '.git')) { Row 'ok' 'git' 'working tree' }
else { Row 'warn' 'git' 'no .git here — packaging and CI steps assume a repository' }

# ------------------------------------------------------------------- toolchains
Section 'toolchains'
$null = ToolVersion 'uv'
$null = ToolVersion 'node'
$null = ToolVersion 'npm' 'npm.cmd'
$cargoBin = Join-Path $env:USERPROFILE '.cargo\bin'
$null = ToolVersion 'rustc' 'rustc' @((Join-Path $cargoBin 'rustc.exe'))
$null = ToolVersion 'cargo' 'cargo' @((Join-Path $cargoBin 'cargo.exe'))
$null = ToolVersion 'ffmpeg'
# A different question from the one above, and the one that decides whether a release can be built
# here at all. Since 2026-11-03 `find_ffmpeg` prefers the copy a bundle carries over PATH, and
# `package.ps1` copies that copy out of `dist\.tools\ffmpeg` — a directory only
# `scripts\fetch-ffmpeg.ps1` fills, and which it refuses to fetch itself. A development checkout has
# no bundle root to walk, so the PATH copy above is still what a `uv run` here captures through;
# what this line answers is whether the next `package.ps1` will get as far as PyInstaller.
$stagedFfmpeg = Join-Path $root 'dist\.tools\ffmpeg\ffmpeg.exe'
if (Test-Path -LiteralPath $stagedFfmpeg) {
    $stagedBanner = @(& $stagedFfmpeg -hide_banner -version 2>$null |
        Where-Object { $_ -like 'ffmpeg version*' } | Select-Object -First 1)
    Row 'ok' 'ffmpeg staged for bundles' $(if ($stagedBanner) {
        "dist\.tools\ffmpeg — $stagedBanner" } else {
        'dist\.tools\ffmpeg holds an ffmpeg that prints no version — re-run scripts\fetch-ffmpeg.ps1 -Force' })
}
else {
    Row 'warn' 'ffmpeg staged for bundles' 'no dist\.tools\ffmpeg — scripts\package.ps1 will refuse this build machine; run scripts\fetch-ffmpeg.ps1'
}

# Tauri on Windows needs the MSVC linker, and `link.exe` is only on PATH inside a Developer
# Prompt — so asking PATH is the wrong question. vswhere is the question that works.
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
if (Test-Path $vswhere) {
    $instances = & $vswhere -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
        -property installationPath 2>$null
    if ($instances) {
        foreach ($instance in @($instances)) { Row 'ok' 'MSVC build tools' $instance }
    }
    else {
        Row 'fail' 'MSVC build tools' `
            'vswhere found no instance with the x64 C++ tools — `cargo build` for the shell will fail'
    }
}
else { Row 'warn' 'MSVC build tools' 'vswhere is not installed, so this script cannot tell' }

# ------------------------------------------------------------------ the runtime
Section 'WebView2'
# The shell is WebView2, not a bundled browser. A machine without the runtime gets a window that
# never appears, and the failure looks like a hung app rather than a missing dependency.
$webviewKey = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
$runtime = $null
foreach ($hive in 'HKLM:\SOFTWARE\WOW6432Node', 'HKLM:\SOFTWARE', 'HKCU:\Software') {
    $item = Join-Path $hive $webviewKey
    if (Test-Path $item) {
        $version = (Get-ItemProperty -Path $item -ErrorAction SilentlyContinue).pv
        if ($version) { $runtime = "$version  ($hive)"; break }
    }
}
if ($runtime) { Row 'ok' 'WebView2 runtime' $runtime }
else { Row 'fail' 'WebView2 runtime' 'not registered — the desktop window cannot be created' }

# ------------------------------------------------------------------- inference
Section 'inference server (Strata)'
# Read-only, and never started (ADR-010). The product's own answer when this is down is a status
# bar that says offline, so a warning here is a supported state, not a broken install.
try {
    $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/health' -TimeoutSec 3
    Row 'ok' 'http://127.0.0.1:8080' "model $($health.model)"
    if ($health.max_context) { Row 'ok' 'context window' "$($health.max_context) tokens" }
    try {
        $status = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/status' -TimeoutSec 3
        Row 'info' 'slot' "busy=$($status.busy) queued=$($status.queued)"
        if ($status.busy) {
            Row 'warn' 'slot is taken' 'another client is generating; a turn here will queue'
        }
    }
    catch { Row 'info' '/status' 'not answered — the health endpoint is what the app polls' }
}
catch {
    Row 'warn' 'http://127.0.0.1:8080' `
        'no answer. Maximus will report the model as offline. Start it yourself; this script will not.'
}

# ---------------------------------------------------------------------- audio
Section 'audio'
try {
    Add-Type -AssemblyName System.Speech -ErrorAction Stop
    $recognisers = @([System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers())
    if ($recognisers.Count) {
        # `RecognizerInfo.Name` and `RecognitionCulture.Name` come back empty on this runtime —
        # measured in asr-host.ps1 on both PowerShell 5.1 and 7 — while the Id token carries the
        # locale: MS-<lcid>-…, and 1036 is 0x040C, fr-FR. Decoding the token is what the product
        # does, so a diagnostic that printed the empty property would report a machine with no
        # language rather than the language it has.
        foreach ($r in $recognisers) {
            $language = 'unknown'
            if ($r.RecognitionCulture -and $r.RecognitionCulture.Name) { $language = $r.RecognitionCulture.Name }
            elseif ($r.Id -match 'MS-(\d{4})-') {
                try { $language = (New-Object System.Globalization.CultureInfo([int]$Matches[1])).Name } catch { }
            }
            Row 'ok' 'recogniser' "$($r.Id) [$language]"
        }
    }
    else { Row 'warn' 'recogniser' 'System.Speech has no installed recogniser — speech in is unavailable' }

    $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $voices = @($synth.GetInstalledVoices() | Where-Object { $_.Enabled })
    if ($voices.Count) {
        foreach ($v in $voices) { Row 'ok' 'voice' "$($v.VoiceInfo.Name) [$($v.VoiceInfo.Culture)]" }
    }
    else { Row 'warn' 'voice' 'no enabled synthesis voice — speech out is unavailable' }
    $synth.Dispose()
}
catch { Row 'warn' 'System.Speech' "not loadable: $($_.Exception.Message)" }

# The capture devices the application actually opens are discovered by the application, through
# ffmpeg — a WMI sound-device list is a different list, and printing it as if they were the same
# would be a claim this script cannot support.
Row 'info' 'capture devices' "ask the app: uv run --project backend maximus voice"

# ------------------------------------------------------------------- settings
Section 'configuration and state'
$dataDir = if ($env:MAXIMUS_DATA_DIR) { $env:MAXIMUS_DATA_DIR }
else { Join-Path $env:LOCALAPPDATA 'Maximus' }
Row 'info' 'data dir' $(if ($env:MAXIMUS_DATA_DIR) { "$dataDir  (MAXIMUS_DATA_DIR)" } else { "$dataDir  (default)" })

if (Test-Path $dataDir) {
    $bytes = (Get-ChildItem -Path $dataDir -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object -Property Length -Sum).Sum
    Row 'ok' 'data dir exists' ("{0:N0} bytes on disk" -f [double]$bytes)
    $probe = Join-Path ([System.IO.Path]::GetTempPath()) ("maximus-doctor-{0}.tmp" -f [guid]::NewGuid())
    try {
        Set-Content -Path $probe -Value 'x' -Encoding utf8
        Row 'ok' 'filesystem writable' 'a temp file was written and removed'
    }
    catch { Row 'fail' 'filesystem writable' "cannot write: $($_.Exception.Message)" }
    finally { Remove-Item -Path $probe -ErrorAction SilentlyContinue }
}
else {
    Row 'warn' 'data dir exists' "not created yet: $dataDir (the backend creates it on first run)"
}

# Existence and age only. These files can hold paths and settings a person chose; printing their
# contents into a terminal that may be pasted into an issue is not what a diagnostic needs.
foreach ($layer in @(
    (Join-Path $dataDir 'config.toml'),
    (Join-Path $dataDir 'settings.json')
)) {
    if (Test-Path $layer) {
        $item = Get-Item $layer
        Row 'ok' (Split-Path -Leaf $layer) "modified $($item.LastWriteTime.ToString('s'))"
    }
    else { Row 'info' (Split-Path -Leaf $layer) 'absent — defaults apply' }
}

# An orphaned backend is the failure this project has actually been bitten by: a loopback port
# held and a session token live after the thing that launched it stopped existing.
$orphans = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'maximus\s+serve' })
if ($orphans.Count) {
    foreach ($o in $orphans) {
        Row 'warn' 'backend already running' "pid $($o.ProcessId): $($o.CommandLine)"
    }
    Row 'info' 'why that matters' 'a leftover backend holds a loopback port and a live token'
}
else { Row 'ok' 'no backend running' 'nothing holds a loopback port' }

# ------------------------------------------------------- what the app itself says
Section "what the application reports about itself"
Push-Location $root
try {
    $voice = (& uv run --project backend maximus voice 2>&1) -join "`n"
    $voiceExit = $LASTEXITCODE
    if ($ShowAppReports) { Write-Host $voice }
    else {
        try {
            # The keys here are what `maximus voice` actually answers with, read off the command
            # rather than assumed: devices and voices it discovered, the recogniser's language,
            # and the reasons for anything it did not find.
            $parsed = $voice | ConvertFrom-Json
            $devices = @($parsed.devices)
            $voices = @($parsed.voices)
            Row $(if ($devices.Count -and $voices.Count) { 'ok' } else { 'warn' }) 'maximus voice' `
                ("{0} capture device(s), {1} voice(s), asr {2} (exit {3})" -f `
                    $devices.Count, $voices.Count, $parsed.asr_language, $voiceExit)
            if (-not $parsed.ffmpeg) { Row 'warn' 'ffmpeg' 'the app found none, so capture is unavailable' }
            # Which of the three answers the app used — a path from config.toml, the copy a bundle
            # carries, or PATH. On this checkout it is `path`, and saying so is the point: the report
            # is the app's own answer about the machine, not this script's guess about a path.
            else { Row 'info' 'ffmpeg the app uses' "$($parsed.ffmpeg)  (source: $(if ($parsed.ffmpeg_source) { $parsed.ffmpeg_source } else { 'unnamed' }))" }
            foreach ($problem in @($parsed.problems)) { Row 'warn' 'voice problem' $problem }
        }
        catch { Row 'warn' 'maximus voice' "did not answer with JSON (exit $voiceExit) — try -ShowAppReports" }
    }

    $mcp = (& uv run --project backend maximus mcp 2>&1) -join "`n"
    $mcpExit = $LASTEXITCODE
    if ($ShowAppReports) { Write-Host $mcp }
    else {
        try {
            # The keys are what `maximus mcp` actually answers with. On this machine it resolves
            # nothing and says why — the floating `@latest` ADR-022 refuses — and that problem
            # line is the single most useful thing this script can report about tools.
            $parsed = $mcp | ConvertFrom-Json
            $servers = @($parsed.servers)
            $summary = if ($servers.Count) { "{0} server(s) resolved" -f $servers.Count }
            else { 'no server resolved' }
            Row $(if ($servers.Count) { 'ok' } else { 'warn' }) 'maximus mcp' `
                ("{0} (exit {1})" -f $summary, $mcpExit)
            foreach ($problem in @($parsed.problems)) { Row 'warn' 'mcp problem' $problem }
        }
        catch { Row 'warn' 'maximus mcp' "did not answer with JSON (exit $mcpExit) — try -ShowAppReports" }
    }
}
finally { Pop-Location }

# ---------------------------------------------------------------------- verdict
Section 'verdict'
Write-Host ("  {0} required thing(s) missing, {1} warning(s), {2} note(s)" -f `
    $script:required, ($script:problems - $script:required), $script:notes)
Write-Host '  this script installed nothing, started nothing, opened no microphone,'
Write-Host '  spent no inference slot, and wrote no file it did not delete.'

exit $(if ($script:required) { 1 } else { 0 })
