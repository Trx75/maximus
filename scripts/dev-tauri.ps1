#Requires -Version 7.0
<#
.SYNOPSIS
    Development launcher for the real desktop window: `npm run tauri dev`.

.DESCRIPTION
    The Rust shell spawns the backend itself (sidecar.rs), so this script starts no
    Python process of its own — it only prepares the environment and runs the Tauri CLI.

    It also opens a loopback Chrome DevTools port on the WebView2 runtime, which any CDP
    client can drive to measure the real window. That port exists only for as long as this
    run lives, binds loopback only, and is not enabled anywhere in the app itself. Pass
    -CdpPort 0 to skip it.

    Like dev.ps1, this never starts, stops or restarts Strata (ADR-010).
#>
[CmdletBinding()]
param(
    [int]$CdpPort = 9223,
    [switch]$SkipSync
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$appDir = Join-Path $root 'app'
$backendDir = Join-Path $root 'backend'

# ---------------------------------------------------------------- preflight
try {
    $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/health' -TimeoutSec 3
    Write-Host "strata    : $($health.model) (ctx $($health.max_context))" -ForegroundColor DarkGray
}
catch {
    Write-Warning 'Strata is not answering on http://127.0.0.1:8080.'
    Write-Warning 'Maximus will report the model as offline. Start it yourself; this script will not.'
}

if (-not $SkipSync) {
    Push-Location $backendDir
    try {
        # --inexact, because the default sync *uninstalls* whatever the project does not declare,
        # and the speech tier is an optional extra. Measured: launching this script the day after a
        # `-Whisper` build removed faster-whisper, ctranslate2 and onnxruntime from the venv, and
        # the window then logged `recogniser system:MS-1036-80-DESK of 1 available` with every
        # weight still on disk — ADR-055's failure, arriving through the dev launcher instead of
        # the packaging recipe.
        uv sync --quiet --inexact
        if ($LASTEXITCODE -ne 0) { throw "uv sync failed ($LASTEXITCODE)" }
    }
    finally { Pop-Location }
}

# The Rust toolchain lands in %USERPROFILE%\.cargo\bin. A shell that was already open when
# Rust was installed has not picked that up, and the Tauri CLI fails with a message about
# `cargo metadata` that does not mention PATH. Add it for this process only.
if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
    $cargoBin = Join-Path $env:USERPROFILE '.cargo\bin'
    if (Test-Path (Join-Path $cargoBin 'cargo.exe')) {
        $env:PATH = "$cargoBin;$env:PATH"
        Write-Host "toolchain : using $cargoBin (not on this shell's PATH)" -ForegroundColor DarkGray
    }
    else {
        throw "cargo not found on PATH or in $cargoBin — install Rust (rustup) before running the desktop app."
    }
}

# Dev conversations belong in the repo, not in %LOCALAPPDATA%\Maximus where the packaged app
# will keep the user's real history. The Rust shell inherits this environment when it spawns
# the sidecar, and config.py reads MAXIMUS_DATA_DIR. Set it yourself to override.
if (-not $env:MAXIMUS_DATA_DIR) {
    $env:MAXIMUS_DATA_DIR = Join-Path $root 'data'
    Write-Host "storage   : $env:MAXIMUS_DATA_DIR (dev only, not the packaged app's path)" -ForegroundColor DarkGray
}

if ($CdpPort -gt 0) {
    # Not WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: wry always passes its own browser
    # switches, and an explicitly-set value wins over the environment variable, so the
    # variable is silently ignored. The shell reads this one instead — debug builds only,
    # and it refuses anything that is not a port number.
    $env:MAXIMUS_WEBVIEW_DEBUG_PORT = "$CdpPort"
    Write-Host "webview2  : devtools on 127.0.0.1:$CdpPort (loopback, this run only)" -ForegroundColor DarkGray
    Write-Host "          : DevTools endpoint for any CDP client (loopback, this run only)" -ForegroundColor DarkGray
}

Write-Host "tauri     : cargo build, then the window (Ctrl+C stops the shell and its sidecar)" -ForegroundColor Cyan
Push-Location $appDir
try {
    & npm.cmd run tauri dev
    $exit = $LASTEXITCODE
    if ($exit -ne 0) { Write-Warning "tauri dev exited with $exit" }
    exit $exit
}
finally {
    Pop-Location
}
