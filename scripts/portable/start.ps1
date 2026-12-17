<#
    start.ps1 - check what this bundle needs from the machine, then start it.

    Written to be run from inside the portable directory, on a machine that has none of the
    tools that built it. Every line it prints is something it looked at, in the same shape the
    repository's own probes use: `ok` for a check that passed, `warn` for something that will
    probably work but is worth knowing, `FAIL` for something that stops the app from working,
    and `--` for a check it deliberately did not make.

    It changes nothing outside the data directory it is told about, and it never prints a
    credential: an API key is reported as present or absent, by name.

    Usage
        .\start.ps1                      check, then start
        .\start.ps1 -CheckOnly           check and stop
        .\start.ps1 -Engine ollama       ask for Ollama (sets MAXIMUS_LLM_ENGINE for the child)
        .\start.ps1 -Engine anthropic -Model claude-sonnet-5-5
        .\start.ps1 -BaseUrl http://127.0.0.1:11434
        .\start.ps1 -DataDir D:\maximus-test   a throwaway store, for trying it out
        .\start.ps1 -NoBrowser           MAXIMUS_MCP_ENABLED=0, no tool servers at all
        .\start.ps1 -Force               start even when a check failed
        .\start.ps1 -Wait                keep this window open until the app closes
        .\start.ps1 -Help                open the manual in your browser and stop
#>

#Requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('strata', 'anthropic', 'openai', 'ollama', 'custom')]
    [string]$Engine,
    [string]$BaseUrl,
    [string]$Model,
    [string]$DataDir,
    [switch]$CheckOnly,
    [switch]$NoBrowser,
    [switch]$Force,
    [switch]$Wait,
    [switch]$Help,
    [int]$LaunchTimeoutSeconds = 120
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$counts = [ordered]@{ ok = 0; warn = 0; fail = 0; skip = 0 }

function Write-Line([string]$kind, [string]$text) {
    $colour = switch ($kind) {
        'ok' { 'DarkGreen' }
        'warn' { 'DarkYellow' }
        'FAIL' { 'Red' }
        default { 'DarkGray' }
    }
    $tag = if ($kind -eq 'skip') { '  --  ' } else { "  {0,-5}" -f $kind }
    Write-Host ($tag + $text) -ForegroundColor $colour
    if ($counts.Contains($kind)) { $counts[$kind] += 1 }
}

function Write-Section([string]$title) {
    Write-Host ''
    Write-Host "== $title" -ForegroundColor Cyan
}

function Format-Bytes([long]$bytes) {
    if ($bytes -ge 1MB) { return ('{0:N1} MB' -f ($bytes / 1MB)) }
    if ($bytes -ge 1KB) { return ('{0:N1} KB' -f ($bytes / 1KB)) }
    return "$bytes bytes"
}

# The address each engine uses when nothing names one, copied from
# `backend/maximus/config.py::ENGINE_ENDPOINTS`. Kept here as a literal because this script runs
# on a machine with no source tree to read; if the two ever disagree, the config is right and
# this line is the bug.
$engineEndpoints = [ordered]@{
    strata = 'http://127.0.0.1:8080'
    anthropic = 'https://api.anthropic.com/v1'
    openai = 'https://api.openai.com/v1'
    ollama = 'http://127.0.0.1:11434'
    custom = ''
}

# The manual, asked for by name and nothing else. The window's "help" chip does the same thing from
# inside the application; this is the route that still works when the window is the thing that is
# broken, which is precisely when a manual is worth reading. `Invoke-Item` hands the file to whatever
# this Windows has registered for .html - the same "your own browser, not a window inside the app"
# rule the chip follows, and for the same reason: the person can leave it open beside the app.
if ($Help) {
    $manual = Join-Path $root 'maximus-backend\help\index.html'
    if (-not (Test-Path $manual)) {
        Write-Host 'FAIL  this bundle carries no help folder - maximus-backend\help\index.html' -ForegroundColor Red
        exit 1
    }
    Write-Host "handing the manual to your browser: $manual"
    Invoke-Item $manual
    exit 0
}

Write-Host 'Maximus portable - dependency check' -ForegroundColor White
Write-Host "  bundle: $root"

# ------------------------------------------------------------------- the bundle's own shape
Write-Section 'the bundle'
$required = [ordered]@{
    'maximus.exe' = 'the window'
    'maximus-backend\maximus-backend.exe' = 'the backend this bundle carries'
    'maximus-backend\_internal' = 'the libraries it needs to run'
    'THIRD-PARTY-NOTICES.md' = 'the licence texts that travel with it'
    'readme.txt' = 'the instructions for this directory'
}
$bundleBroken = $false
foreach ($entry in $required.Keys) {
    $path = Join-Path $root $entry
    if (Test-Path $path) {
        $item = Get-Item $path
        $detail = if ($item.PSIsContainer) { 'directory' } else { Format-Bytes $item.Length }
        Write-Line 'ok' "$entry - $detail ($($required[$entry]))"
    }
    else {
        Write-Line 'FAIL' "$entry is missing - this directory is not a complete bundle"
        $bundleBroken = $true
    }
}

# The manual, reported the way the C runtime is: a bundle without it still runs, it just loses the
# "help" chip in the window, because the chip is drawn only when the backend finds the folder. A
# warning rather than a failure, because nothing about answering depends on it - and worth saying out
# loud, because the difference between "the button is missing" and "the button is broken" is a
# question someone will otherwise ask by hand.
$manual = Join-Path $root 'maximus-backend\help\index.html'
if (Test-Path $manual) {
    $helpCount = @(Get-ChildItem (Join-Path $root 'maximus-backend\help') -Filter '*.html' -File).Count
    Write-Line 'ok' "maximus-backend\help - the manual, $helpCount pages, opened by the `help` chip and by start.ps1 -Help"
}
else {
    Write-Line 'warn' 'no maximus-backend\help in this bundle - the window will show no help button'
}

# The retrieval payload, reported the way the manual is: nothing about answering depends on it, and
# the setting that turns it on ships off, so its absence is not a damaged bundle. The line is worth
# printing anyway, because "retrieval is switched off" and "this build cannot do retrieval at all"
# look identical from the window and are different questions to answer. The folder is the one the
# backend looks in (ADR-164: beside its own executable), and the graph inside it is the difference
# between weights that travel and weights a loader can open.
$ragWeights = Join-Path $root 'maximus-backend\models\rag'
if (Test-Path $ragWeights) {
    $ragGraphs = @(Get-ChildItem $ragWeights -Recurse -Filter '*.onnx' -File)
    if ($ragGraphs.Count -gt 0) {
        $ragBytes = ($ragGraphs | Measure-Object Length -Sum).Sum
        Write-Line 'ok' ("maximus-backend\models\rag - the embedder's weights, {0} ONNX graph(s), {1} - document retrieval runs on this machine's CPU, no download" -f $ragGraphs.Count, (Format-Bytes $ragBytes))
    }
    else {
        Write-Line 'warn' 'maximus-backend\models\rag holds no ONNX graph - this bundle staged weights its own loader cannot open'
    }
}
else {
    Write-Line 'skip' 'no maximus-backend\models\rag - this bundle was built without the retrieval payload, so document retrieval is not available in it'
}

# The C runtime is inside the bundle, so a machine without the Visual C++ redistributable is
# not a problem. Checked rather than assumed: PyInstaller is what puts it there, and a recipe
# change could stop it.
$vcRuntime = Join-Path $root 'maximus-backend\_internal\VCRUNTIME140.dll'
if (Test-Path $vcRuntime) {
    Write-Line 'ok' 'VCRUNTIME140.dll travels inside the bundle - no Visual C++ redistributable needed'
}
else {
    Write-Line 'warn' 'no VCRUNTIME140.dll inside the bundle - this machine may need the Visual C++ redistributable'
}

if (-not [Environment]::Is64BitOperatingSystem) {
    Write-Line 'FAIL' 'this is a 32-bit Windows; the bundled backend is 64-bit and will not run'
    $bundleBroken = $true
}
else {
    Write-Line 'ok' '64-bit Windows'
}

# ------------------------------------------------------------------- WebView2, the one real dependency
Write-Section 'WebView2'
# The runtime the window is drawn with. Windows 11 ships it; Windows 10 usually has it through
# Edge. It is the only thing in this bundle that is not carried inside the folder.
$webviewVersion = $null
$clientKey = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
foreach ($hive in @('HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients', 'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients', 'HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients')) {
    $key = Join-Path $hive $clientKey
    if (Test-Path $key) {
        $pv = (Get-ItemProperty -Path $key -ErrorAction SilentlyContinue).pv
        if ($pv -and $pv -ne '0.0.0.0') { $webviewVersion = $pv; break }
    }
}
if (-not $webviewVersion) {
    foreach ($candidate in @(
        "${env:ProgramFiles(x86)}\Microsoft\EdgeWebView\Application",
        "$env:ProgramFiles\Microsoft\EdgeWebView\Application"
    )) {
        if (Test-Path $candidate) {
            $found = Get-ChildItem $candidate -Directory -ErrorAction SilentlyContinue |
                Where-Object { Test-Path (Join-Path $_.FullName 'msedgewebview2.exe') } |
                Sort-Object Name -Descending | Select-Object -First 1
            if ($found) { $webviewVersion = "$($found.Name) (folder)"; break }
        }
    }
}
if ($webviewVersion) {
    Write-Line 'ok' "WebView2 runtime present - version $webviewVersion"
}
else {
    Write-Line 'FAIL' 'no WebView2 runtime found - the window cannot be created. Install the Evergreen runtime: https://developer.microsoft.com/microsoft-edge/webview2/'
}

# ------------------------------------------------------------------- the frozen backend answers
Write-Section 'the bundled backend'
$sidecar = Join-Path $root 'maximus-backend\maximus-backend.exe'
if (Test-Path $sidecar) {
    # `--help` is the cheapest thing that proves the frozen build imports: argparse runs after
    # every module has loaded, so an exit 0 means the bundle's Python and its dependencies are
    # readable on this machine. It starts no server and writes nothing.
    try {
        # Not `$help`: the `-Help` switch above is the same variable, because PowerShell names are
        # case-insensitive, and a `[switch]` refuses a string. Measured 2026-10-19: the first build
        # with `-Help` reported "the bundled backend could not be run at all: Cannot convert value
        # "System.String" to type "SwitchParameter"", which reads like a damaged bundle and is a
        # naming collision. The message is what a stranger sees, so the name here is chosen on purpose.
        $sidecarHelp = & $sidecar --help 2>&1 | Out-String
        if ($LASTEXITCODE -eq 0 -and $sidecarHelp -match 'usage: maximus') {
            Write-Line 'ok' 'the bundled backend starts and answers on its own'
        }
        else {
            Write-Line 'FAIL' "the bundled backend exited $LASTEXITCODE without answering - the bundle is damaged or this machine refuses it"
            $bundleBroken = $true
        }
    }
    catch {
        Write-Line 'FAIL' "the bundled backend could not be run at all: $($_.Exception.Message)"
        $bundleBroken = $true
    }
}
else {
    Write-Line 'skip' 'no bundled backend to run - already reported missing above'
}

# Two Maximus shells cannot both create a WebView2 on one Windows user account: measured on the
# machine that builds this bundle, the second one dies in its setup hook with
# `WindowsError 0x8007139F`. Named here because the failure reads like a packaging bug and is not.
$otherShell = @(Get-Process -Name 'maximus' -ErrorAction SilentlyContinue)
if ($otherShell.Count -gt 0) {
    Write-Line 'warn' ("a Maximus window is already running (pid {0}) - a second one may fail with WebView2 error 0x8007139F; close the first or use -Force" -f ($otherShell.Id -join ', '))
}
else {
    Write-Line 'ok' 'no other Maximus window is running'
}

# ------------------------------------------------------------------- where it will write
Write-Section 'the data directory'
$resolvedData = if ($DataDir) { $DataDir } elseif ($env:MAXIMUS_DATA_DIR) { $env:MAXIMUS_DATA_DIR } else { Join-Path $env:LOCALAPPDATA 'Maximus' }
if ($CheckOnly -and -not (Test-Path $resolvedData)) {
    # A check that creates the thing it is checking has stopped checking. `-CheckOnly` is what
    # someone runs on a machine they are only looking at, and `-DataDir` is what they pass when they
    # want the looking to land somewhere throwaway; making a directory here would leave a folder
    # behind from a run whose whole promise is that it stopped at the checking.
    Write-Line 'skip' "$resolvedData does not exist yet - -CheckOnly does not create it, so its writability is not measured"
}
else {
    try {
        if (-not (Test-Path $resolvedData)) { New-Item -ItemType Directory -Path $resolvedData -Force | Out-Null }
        $probe = Join-Path $resolvedData '.maximus-write-probe'
        Set-Content -Path $probe -Value 'probe' -Encoding ascii
        Remove-Item $probe -Force
        Write-Line 'ok' "it can write to $resolvedData (store, logs and settings go here)"
    }
    catch {
        Write-Line 'FAIL' "cannot write to ${resolvedData}: $($_.Exception.Message)"
        $bundleBroken = $true
    }
}

# ------------------------------------------------------------------- which model will answer
Write-Section 'the model that answers'
# Precedence, the same order the backend resolves it in: the flag, then the environment, then
# whatever config.toml says, then the built-in default (strata).
$configEngine = $null
$configPath = Join-Path $resolvedData 'config.toml'
if (Test-Path $configPath) {
    $text = Get-Content $configPath -Raw
    $block = [regex]::Match($text, '(?ms)^\[llm\](.*?)(?=^\[|\z)')
    if ($block.Success) {
        $found = [regex]::Match($block.Groups[1].Value, '(?m)^\s*engine\s*=\s*"([^"]+)"')
        if ($found.Success) { $configEngine = $found.Groups[1].Value }
    }
    Write-Line 'ok' "a config.toml is already here - $configPath"
}
else {
    Write-Line 'warn' "no config.toml in $resolvedData - a fresh install, so the built-in defaults apply (engine strata, shell off)"
}

$chosen = if ($Engine) { $Engine } elseif ($env:MAXIMUS_LLM_ENGINE) { $env:MAXIMUS_LLM_ENGINE } elseif ($configEngine) { $configEngine } else { 'strata' }
$source = if ($Engine) { '-Engine' } elseif ($env:MAXIMUS_LLM_ENGINE) { 'MAXIMUS_LLM_ENGINE' } elseif ($configEngine) { 'config.toml' } else { 'the built-in default' }
Write-Line 'ok' "engine '$chosen' ($source)"

$endpoint = if ($BaseUrl) { $BaseUrl }
elseif ($env:MAXIMUS_LLM_BASE_URL) { $env:MAXIMUS_LLM_BASE_URL }
elseif ($chosen -eq 'anthropic' -and $env:ANTHROPIC_BASE_URL) { $env:ANTHROPIC_BASE_URL }
else { $engineEndpoints[$chosen] }

if (-not $endpoint) {
    # Two different mistakes land here. An unknown name is refused by the backend's own model
    # (config.py::LLMConfig.engine is a Literal, so pydantic rejects it), so saying "pass
    # -BaseUrl" would send someone to fix the wrong thing.
    if (-not $engineEndpoints.Contains($chosen)) {
        Write-Line 'FAIL' "engine '$chosen' (from $source) is not one of $(($engineEndpoints.Keys | Sort-Object) -join ', ') - the backend will refuse that name too"
    }
    else {
        Write-Line 'FAIL' "engine '$chosen' has no address - pass -BaseUrl, or set MAXIMUS_LLM_BASE_URL"
    }
}
else {
    $uri = $null
    # Absolute, spelled out: the two-argument form does not exist on Uri, and under
    # Set-StrictMode that typo is a terminating error rather than a wrong answer.
    if ([Uri]::TryCreate($endpoint, [UriKind]::Absolute, [ref]$uri)) {
        if ($uri.Scheme -in @('http', 'https') -and $uri.Host -in @('127.0.0.1', 'localhost', '::1')) {
            $client = New-Object System.Net.Sockets.TcpClient
            try {
                $async = $client.BeginConnect($uri.Host, $uri.Port, $null, $null)
                if ($async.AsyncWaitHandle.WaitOne(1500) -and $client.Connected) {
                    $client.EndConnect($async)
                    Write-Line 'ok' "something is listening on $endpoint"
                }
                else {
                    Write-Line 'warn' "nothing is listening on $endpoint - the app will open and answer nothing until that server is up, or until you point it elsewhere (-Engine ollama / -BaseUrl ...)"
                }
            }
            catch {
                Write-Line 'warn' "cannot reach $endpoint - $($_.Exception.Message)"
            }
            finally { $client.Close() }
        }
        else {
            Write-Line 'skip' "$endpoint is not loopback - no connection is made from here, so reachability is not checked"
        }
    }
    else {
        Write-Line 'FAIL' "'$endpoint' does not parse as a URL"
    }
}

# Keys are reported by name and by presence only. The value is never read into this script's
# output, and the app keeps its own key out of anything the page can read.
$keyNames = @('MAXIMUS_LLM_API_KEY')
if ($chosen -eq 'anthropic') { $keyNames += 'ANTHROPIC_API_KEY' }
if ($chosen -eq 'openai') { $keyNames += 'OPENAI_API_KEY' }
$haveKey = $false
foreach ($name in $keyNames) {
    $entry = Get-Item "env:$name" -ErrorAction SilentlyContinue
    if ($null -ne $entry -and $entry.Value) { Write-Line 'ok' "$name is set (value not shown)"; $haveKey = $true }
}
if (-not $haveKey) {
    if ($chosen -in @('anthropic', 'openai')) {
        Write-Line 'FAIL' "engine '$chosen' needs a key - set $((($keyNames | Select-Object -Last 1))) before starting"
    }
    elseif ($chosen -eq 'custom') {
        Write-Line 'warn' 'no key found; a custom endpoint may or may not need one'
    }
    else {
        Write-Line 'skip' 'no API key in the environment - strata and Ollama need none'
    }
}
if ($Model) { Write-Line 'ok' "model '$Model' (MAXIMUS_LLM_MODEL for the child process)" }
else { Write-Line 'skip' 'no model named - the engine answers with its own model list, which is what the panel shows' }

# ------------------------------------------------------------------- the microphone
Write-Section 'the microphone'
# Since 2026-11-03 this folder carries its own ffmpeg, in tools\ffmpeg, and that copy is the one the
# window uses. `maximus\voice\capture.py::find_ffmpeg` answers in three steps - the configured path,
# then the copy that came with the build, then PATH - and this section walks the same three in the
# same order, so what is printed here is what the backend will do rather than a second opinion about
# it. A bundle built with -NoFfmpeg has no tools\ffmpeg and the machine's own copy matters again,
# exactly as it did before that date.
#
# With no ffmpeg at all the backend says so in its own words - "ffmpeg was not found, so microphone
# capture is unavailable" - and the wake word and dictation are simply off. That sentence lands in a
# log, where nobody looking at a fresh install is standing, so it is said here as well: a person who
# has just unpacked this folder learns the microphone is off before discovering it by speaking.
$configuredFfmpeg = ''
if (Test-Path $configPath) {
    $voiceBlock = [regex]::Match((Get-Content $configPath -Raw), '(?ms)^\[voice\](.*?)(?=^\[|\z)')
    if ($voiceBlock.Success) {
        $ffmpegLine = [regex]::Match($voiceBlock.Groups[1].Value, '(?m)^\s*ffmpeg_path\s*=\s*"([^"]+)"')
        if ($ffmpegLine.Success) { $configuredFfmpeg = $ffmpegLine.Groups[1].Value }
    }
}
$ffmpeg = $null
$ffmpegFrom = ''
if ($configuredFfmpeg) {
    if (Test-Path -LiteralPath $configuredFfmpeg) { $ffmpeg = $configuredFfmpeg; $ffmpegFrom = 'voice.ffmpeg_path' }
}
else {
    # The copy that came with this folder, at the address `capture.py::shipped_ffmpeg` looks at, and
    # ahead of PATH in the same order the backend uses. A machine that installed ffmpeg deliberately
    # and did not name it in config.toml now gets this copy instead of its own; the line below says
    # which one answered so that change is visible rather than something to work out from a path.
    $bundledFfmpeg = Join-Path $root 'tools\ffmpeg\ffmpeg.exe'
    if (Test-Path -LiteralPath $bundledFfmpeg) { $ffmpeg = $bundledFfmpeg; $ffmpegFrom = 'this folder' }
    else {
        $ffmpegCommand = Get-Command ffmpeg -ErrorAction SilentlyContinue
        if ($ffmpegCommand) { $ffmpeg = $ffmpegCommand.Source; $ffmpegFrom = 'PATH' }
    }
}
if ($ffmpeg) {
    Write-Line 'ok' "ffmpeg is $ffmpeg (found by $ffmpegFrom) - the microphone can be opened"
    if ($ffmpegFrom -eq 'this folder') {
        # Run, not just found: seven DLLs travel beside this exe and a payload that lost one holds an
        # ffmpeg that does not start. `-version` loads the image, so it answers only when the copy is
        # whole. Warn rather than FAIL, because the rest of the window works without a microphone and
        # a damaged capture path is not a reason to refuse to open one.
        $ffmpegBanner = @(& $ffmpeg -hide_banner -version 2>&1 |
            Where-Object { $_ -like 'ffmpeg version*' } | Select-Object -First 1)
        if ($ffmpegBanner) { Write-Line 'ok' "it answers: $($ffmpegBanner[0])" }
        else { Write-Line 'warn' 'the ffmpeg in this folder printed no version - a library it needs is missing, so capture, the wake word and dictation will fail' }
    }
}
elseif ($configuredFfmpeg) {
    # The configured path wins in the backend too, and wins by *refusing* to fall back to PATH
    # (`find_ffmpeg` returns None the moment a configured path is not a file), so a typo there turns
    # a machine that has ffmpeg into one that does not.
    Write-Line 'FAIL' "voice.ffmpeg_path names $configuredFfmpeg, which is not a file - and a configured path that does not exist does not fall back to PATH, so microphone capture is unavailable"
}
else {
    Write-Line 'warn' 'no ffmpeg in this folder and none on PATH - this bundle was built with -NoFfmpeg; the microphone stays off (capture, the wake word and dictation) until you install one, drop a copy at tools\ffmpeg\ffmpeg.exe, or set voice.ffmpeg_path in config.toml'
}

# ------------------------------------------------------------------- the skill fetcher
# The one tool the window offers on every build: the skills panel searches a public index of skills
# and installs from it, and it decides whether to offer that by finding this entry point at launch.
# Checked the way the backend checks it - the file, and the node staged beside it - and then run,
# because a copy that will not start under its own runtime is a packaging failure the person would
# otherwise meet as a flat refusal inside a panel. Nothing is searched here: a search reaches the
# network, and this script checks the machine rather than using it.
Write-Section 'skill fetcher'
$tools = Join-Path $root 'tools'
$node = Join-Path $tools 'node.exe'
$skillEntry = Join-Path $tools 'node_modules\skills\bin\cli.mjs'
# Reported once, here, because this is the section that exists on every build: the runtime under
# tools\ is what the fetcher below and the browser tools further down both run on, and a bundle that
# carries one without the other is a packaging mistake either way.
if (Test-Path $node) {
    # Answered, not just present. This printed `ok` for a node.exe that staged but would not
    # run - a truncated copy, a machine whose loader refuses it - and every tool under tools\
    # that needs node then failed with this line above them in the log reading `ok`. The
    # version probes below already check their exit code; the runtime they run under was the
    # one check that could not fail.
    $nodeVersion = ''
    $nodeExit = 1
    try { $nodeVersion = (& $node --version 2>&1) -join ''; $nodeExit = $LASTEXITCODE } catch { }
    if ($nodeExit -eq 0) {
        Write-Line 'ok' "the bundle carries its own node - $($nodeVersion.Trim()) (nothing needs to be installed)"
    }
    else {
        Write-Line 'FAIL' "the bundled node.exe exited $nodeExit answering --version - it is staged but does not run, and every tool under tools\ that needs node will fail with it. Rebuild with scripts\package.ps1."
    }
}
if (-not (Test-Path $skillEntry)) {
    Write-Line 'FAIL' 'no skill fetcher under tools\node_modules\skills - the skills panel cannot search or install. Rebuild with scripts\package.ps1, or set [skills].cli_path in config.toml to a copy you trust'
}
elseif (-not (Test-Path $node)) {
    Write-Line 'FAIL' 'the skill fetcher is staged but tools\node.exe is not - it cannot run without the runtime staged beside it'
}
else {
    try {
        $skillVersion = (& $node $skillEntry --version 2>&1) -join ''
        if ($LASTEXITCODE -eq 0) {
            Write-Line 'ok' "skills $($skillVersion.Trim()) runs under the bundled node - the skills panel can search the index and install from it"
        }
        else { Write-Line 'FAIL' "the skill fetcher exited $LASTEXITCODE under the bundled node" }
    }
    catch { Write-Line 'FAIL' "the skill fetcher could not be run: $($_.Exception.Message)" }
}

# ------------------------------------------------------------------- the browser tooling
Write-Section 'browser tools'
# Not gated on tools\ existing: every build carries that folder now, holding the skill fetcher above
# and the node that runs it. The Playwright packages are the honest test of what this build was asked
# for - a -Browser build that lost one of its two entry points still has the directory, and still
# gets the FAIL below.
if (-not (Test-Path (Join-Path $tools 'node_modules\@playwright'))) {
    Write-Line 'skip' 'no Playwright packages under tools\ - this bundle was built without -Browser, so no browser tool server is offered'
}
else {
    foreach ($entry in @(
        @{ Label = 'the MCP server'; Path = 'node_modules\@playwright\mcp\cli.js' },
        @{ Label = 'the CLI'; Path = 'node_modules\@playwright\cli\playwright-cli.js' }
    )) {
        $entryPath = Join-Path $tools $entry.Path
        if (-not (Test-Path $entryPath)) {
            Write-Line 'FAIL' "$($entry.Label) entry point is missing from tools\"
            continue
        }
        try {
            $reported = (& $node $entryPath --version 2>&1) -join ''
            if ($LASTEXITCODE -eq 0) { Write-Line 'ok' "$($entry.Label) runs under the bundled node - $($reported.Trim())" }
            else { Write-Line 'FAIL' "$($entry.Label) exited $LASTEXITCODE under the bundled node" }
        }
        catch {
            Write-Line 'FAIL' "$($entry.Label) could not be run: $($_.Exception.Message)"
        }
    }

    # Which browser the tools would drive, walked in the order the backend walks it
    # (browser/discovery.py::find_browser): a cache staged inside this bundle, then the Playwright
    # cache this Windows account already has, then Edge, then Chrome. The first hit is the one that
    # gets opened, so the line names that one rather than everything that happens to exist. Listing
    # every candidate once described a browser this app never opens: on the machine that built this
    # bundle the account cache wins over the installed Edge, and the log says chromium-1248.
    # Every place it looks, kept whether or not it exists: the warn line below has to name them, and
    # a person troubleshooting "the browser tools refuse" needs the paths rather than the fact.
    $cachePaths = @()
    foreach ($cache in @(
        (Join-Path $tools 'ms-playwright'),
        $(if ($env:PLAYWRIGHT_BROWSERS_PATH) { $env:PLAYWRIGHT_BROWSERS_PATH }
            elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'ms-playwright' }
            else { $null })
    )) {
        if ($cache -and ($cachePaths -notcontains $cache)) { $cachePaths += $cache }
    }
    $caches = @($cachePaths | Where-Object { Test-Path $_ })
    $browserRoots = @(
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
        "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
    )

    $browser = $null
    foreach ($cache in $caches) {
        $builds = @(Get-ChildItem $cache -Directory -ErrorAction SilentlyContinue |
            Where-Object { Test-Path (Join-Path $_.FullName 'chrome-win64\chrome.exe') } |
            ForEach-Object {
                if ($_.Name -match '^chromium-(\d+)$') {
                    [pscustomobject]@{ Revision = [int]$Matches[1]; Path = $_.FullName }
                }
            } |
            Sort-Object Revision -Descending)
        if ($builds.Count -gt 0) {
            $browser = ('chromium-{0}, from {1}' -f $builds[0].Revision, $builds[0].Path)
            break
        }
    }
    if (-not $browser) {
        foreach ($candidate in $browserRoots) {
            if (Test-Path $candidate) {
                $browser = "$(Split-Path $candidate -Leaf), at $candidate"
                break
            }
        }
    }
    if ($browser) {
        Write-Line 'ok' "the browser tools will drive $browser"
    }
    else {
        # readme.txt section 6 and section 9 both say this line names the places that were searched,
        # so it names them. A warn that only says "no browser" sends the reader to guess which of the
        # six paths they were expected to have.
        $searched = (@($cachePaths) + @($browserRoots) | Select-Object -Unique) -join '; '
        Write-Line 'warn' ("no staged browser, no Playwright cache, no Edge and no Chrome - the " +
            "browser tools will refuse to start. Searched: $searched. Rebuild with -BrowserCache, " +
            'install Edge or Chrome, or point [browser].executable_path at one.')
    }
}

# The recogniser is a build-time choice, not a machine one.
$whisper = Join-Path $root 'maximus-backend\models\whisper'
if (Test-Path $whisper) { Write-Line 'ok' 'the speech recogniser is staged in this bundle' }
else { Write-Line 'skip' 'no staged recogniser - this build excluded it; the recogniser built into Windows is still used if voice is enabled' }

# The voice is not a build-time choice any more. Every build of package.ps1 stages the engine and the
# two voices the product names unless it was asked with -NoPiper, and the shipped engine default is
# Piper with no fallback to the Windows voice - so a bundle with no voice here is a bundle that will
# answer in writing, and this is the line that says so before someone turns the voice on to find it
# out. Checked by glob: the two names belong to maximus\voice\tts_piper.py, not to this script.
$voices = @(Get-ChildItem (Join-Path $root 'maximus-backend\models\piper') -Filter '*.onnx' -File -ErrorAction SilentlyContinue)
if ($voices.Count) {
    Write-Line 'ok' ("the answer is spoken on this machine by $($voices.Count) local voice(s): " +
        (($voices | ForEach-Object { $_.BaseName }) -join ', '))
}
else {
    Write-Line 'warn' ('no local voice in this bundle (built with -NoPiper) - the window answers in ' +
        'writing. Fetch the pair into your data directory with scripts\fetch-piper-voices.py, or set ' +
        '[voice] tts_engine = "system" in config.toml to speak with a voice Windows installed.')
}

# ------------------------------------------------------------------ the tool servers
Write-Section 'tool servers'
# The one server this build ships as a switched-off default (windows-mcp; the search row that used
# to ride this environment left with ADR-183) runs out of a Python environment the bundle carries,
# so that switching it on in the tool servers panel does not need uv installed and does not
# download anything. A bundle built without
# -McpTools still shows the row; it just cannot start it, and this is the line that says so
# before the person finds it out by pressing the switch.
$mcpPython = Join-Path $tools 'mcp\python\python.exe'
if (-not (Test-Path $mcpPython)) {
    Write-Line 'skip' 'no Python environment under tools\mcp - this bundle was built without -McpTools, so the windows-mcp row needs uvx on PATH'
}
else {
    try {
        # -I so what this proves is the staged environment: no user site-packages, no PYTHONPATH,
        # and nothing from the current directory on the import path.
        $reported = (& $mcpPython -I -c 'import mcp, windows_mcp, importlib.metadata as md; print(md.version("windows-mcp"), md.version("mcp"))' 2>&1) -join ''
        if ($LASTEXITCODE -eq 0) {
            Write-Line 'ok' "the bundled tool-server environment imports the desktop server - windows-mcp and mcp at $($reported.Trim())"
        }
        else { Write-Line 'FAIL' "the bundled tool-server environment exited ${LASTEXITCODE}: $($reported.Trim())" }
    }
    catch {
        Write-Line 'FAIL' "the bundled tool-server environment could not be run: $($_.Exception.Message)"
    }
    foreach ($wrapper in @('windows-mcp.cmd')) {
        if (-not (Test-Path (Join-Path $tools $wrapper))) {
            Write-Line 'warn' "tools\$wrapper is missing - the server can still be started from the panel, just not from this folder"
        }
    }
}

# ------------------------------------------------------------------- summary, then start
Write-Section 'summary'
$line = "{0} ok, {1} warn, {2} FAIL, {3} not checked" -f $counts['ok'], $counts['warn'], $counts['fail'], $counts['skip']
Write-Host $line -ForegroundColor $(if ($counts['fail'] -gt 0) { 'Red' } else { 'DarkGreen' })
# Nothing that only happens once a window is open has been counted yet, so this line is not the last
# word. Remember where the tally stood; if the launch adds a FAIL, the summary is repeated below it.
$failAtSummary = $counts['fail']

if ($CheckOnly) {
    Write-Host ''
    Write-Host '  --  -CheckOnly: nothing was started' -ForegroundColor DarkGray
    exit $(if ($counts['fail'] -gt 0) { 1 } else { 0 })
}

if (($counts['fail'] -gt 0 -or $bundleBroken) -and -not $Force) {
    Write-Host ''
    Write-Host '  not started: fix the FAIL lines above, or pass -Force to try anyway.' -ForegroundColor Red
    exit 1
}

# ------------------------------------------------------------------- start it
Write-Section 'starting'
$scratch = Join-Path $env:TEMP ("maximus-start-" + [Guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $scratch -Force | Out-Null

# The environment the child inherits is the one the backend reads: MAXIMUS_LLM_ENGINE and
# friends are honoured by `config.py::_apply_env`, and the shell passes its own environment
# straight through to the sidecar.
if ($Engine) { $env:MAXIMUS_LLM_ENGINE = $Engine }
if ($BaseUrl) { $env:MAXIMUS_LLM_BASE_URL = $BaseUrl }
if ($Model) { $env:MAXIMUS_LLM_MODEL = $Model }
if ($DataDir) { $env:MAXIMUS_DATA_DIR = $DataDir }
if ($NoBrowser) { $env:MAXIMUS_MCP_ENABLED = '0'; Write-Line 'skip' 'MAXIMUS_MCP_ENABLED=0 - no tool servers will start' }

$outFile = Join-Path $scratch 'shell.out'
$errFile = Join-Path $scratch 'shell.err'
$startedAt = Get-Date
$process = Start-Process -FilePath (Join-Path $root 'maximus.exe') -WorkingDirectory $root `
    -RedirectStandardOutput $outFile -RedirectStandardError $errFile -PassThru
Write-Line 'ok' "maximus.exe started as pid $($process.Id)"

# The shell prints two lines that matter. One names the port the backend it spawned is on, and
# that is the proof the bundle runs end to end. The other names the document the window landed
# on, and that is the proof the bundle has a page to show: a shell compiled without its page
# embedded opens a window that says "127.0.0.1 refused to connect", on a machine where every
# dependency line above reads ok. Measured 2026-10-19 on nine such builds, none of which this
# script caught, because it only ever looked for the first line.
$deadline = (Get-Date).AddSeconds($LaunchTimeoutSeconds)
$launchLine = $null
$documentUrl = $null
$documentDeadline = $null
# The two failure strings are *facts the shell printed*, not verdicts yet. This loop re-reads
# both files whole every 400 ms, so emitting the FAIL on sight re-emitted it on every pass
# afterwards; and a sight-FAIL was untrue by construction, because the shell's own supervision
# restarts a backend that exits before its port, so a line printed at second 3 is no news at
# second 5 if the retry answered. The fact is recorded here once, and judged below - only if
# the run ends without a launch line, which is the state where the fact is the verdict.
$sawWebViewRefusal = $false
$sawBackendNoPort = $false
while ((Get-Date) -lt $deadline) {
    foreach ($file in @($outFile, $errFile)) {
        if (-not (Test-Path $file)) { continue }
        $text = Get-Content $file -Raw -ErrorAction SilentlyContinue
        if (-not $text) { continue }
        $match = [regex]::Match($text, 'maximus:\s*backend\s+(\S+)\s+on\s+(127\.0\.0\.1:\d+)\s+\(protocol\s+v(\d+)\)')
        if ($match.Success -and -not $launchLine) {
            $launchLine = $match
            # The window answers a moment after the backend does. Give it a few seconds rather
            # than calling it missing the instant the port appeared.
            $documentDeadline = (Get-Date).AddSeconds(10)
        }
        $document = [regex]::Match($text, 'maximus:\s*window\s+document\s+(\S+)')
        if ($document.Success) { $documentUrl = $document.Groups[1].Value }
        if ($text -match '0x8007139F') { $sawWebViewRefusal = $true }
        if ($text -match 'exited before reporting its port') { $sawBackendNoPort = $true }
    }
    if ($launchLine -and $documentUrl) { break }
    if ($launchLine -and $documentDeadline -and (Get-Date) -gt $documentDeadline) { break }
    if ($process.HasExited) { break }
    Start-Sleep -Milliseconds 400
}

if ($launchLine) {
    $elapsed = [int]((Get-Date) - $startedAt).TotalSeconds
    Write-Line 'ok' "the backend answered in ${elapsed}s - version $($launchLine.Groups[1].Value) on $($launchLine.Groups[2].Value), protocol v$($launchLine.Groups[3].Value)"
}
elseif ($process.HasExited) {
    Write-Line 'FAIL' "the window closed itself (exit $(if ($null -ne $process.ExitCode) { $process.ExitCode } else { '?' })) - the output below is why"
}
elseif ($sawWebViewRefusal) {
    Write-Line 'FAIL' 'the window could not be created: WebView2 error 0x8007139F - another Maximus shell holds the shared user data folder. Close it and run this again.'
}
elseif ($sawBackendNoPort) {
    Write-Line 'FAIL' 'the backend exited before it reported a port, and the shell never brought one up inside the timeout - read the log in the data directory'
}
else {
    Write-Line 'warn' "no launch line within $LaunchTimeoutSeconds s - the window may still be opening; the log is $(Join-Path $resolvedData 'logs\maximus.log')"
}

# The window's own document, which is the difference between "the app is running" and "a window
# opened". A shell compiled without its page embedded navigates to the dev server from its build
# config instead, so on a machine that is not running one it shows a connection-refused error
# page while the backend it started is perfectly healthy on a port nobody is looking at.
if ($documentUrl) {
    if ($documentUrl -match '^https?://(127\.0\.0\.1|localhost)(:\d+)?(/|$)') {
        Write-Line 'FAIL' ("the window loaded $documentUrl - that is a dev server, not the page inside " +
            'this bundle. Nothing on this machine can fix that: this shell was compiled without its ' +
            'page embedded, so the bundle has to be rebuilt (scripts\package.ps1).')
    }
    else {
        Write-Line 'ok' "the window loaded the page inside the bundle - $documentUrl"
    }
}
elseif ($launchLine) {
    Write-Line 'warn' 'the window never said which document it loaded - if it shows an error page instead of Maximus, the bundle is at fault, not this machine'
}

$logPath = Join-Path $resolvedData 'logs\maximus.log'
if (Test-Path $logPath) { Write-Line 'ok' "the backend is writing a log - $logPath" }

foreach ($file in @($outFile, $errFile)) {
    if (Test-Path $file) {
        $content = (Get-Content $file -Raw -ErrorAction SilentlyContinue)
        if ($content) {
            Write-Host ''
            Write-Host "  $(Split-Path $file -Leaf):" -ForegroundColor DarkGray
            Write-Host ($content.TrimEnd() -replace '^', '    ') -ForegroundColor DarkGray
        }
    }
}

# A FAIL that only appears after the summary contradicts it, and a person reading top-down stops at
# the summary. Measured 2026-10-19: a shell with no page embedded printed "17 ok, 1 warn, 0 FAIL"
# and then, below it, the FAIL that named the real fault - which is how that run read as "all
# messages look ok". So when the launch moved the tally, the tally is printed again, after the lines
# that moved it.
if ($counts['fail'] -gt $failAtSummary) {
    Write-Section 'summary, after the window'
    Write-Host ("{0} ok, {1} warn, {2} FAIL, {3} not checked - the FAIL above is the window's own, not the machine's" -f `
        $counts['ok'], $counts['warn'], $counts['fail'], $counts['skip']) -ForegroundColor Red
}

Write-Host ''
if ($Wait) {
    Write-Host '  waiting for the window to close (Ctrl+C stops waiting, not the app)' -ForegroundColor DarkGray
    Wait-Process -Id $process.Id -ErrorAction SilentlyContinue
}
else {
    Write-Host "  the window is open. Close it to stop the app; the backend goes with it." -ForegroundColor DarkGray
}
exit $(if ($counts['fail'] -gt 0) { 1 } else { 0 })
