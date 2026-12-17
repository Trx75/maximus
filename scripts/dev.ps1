#Requires -Version 7.0
<#
.SYNOPSIS
    Development launcher: backend + Vite, with the handshake wired between them.

.DESCRIPTION
    Starts the Python backend on an ephemeral loopback port, reads its one-line
    handshake, and writes app/.env.local so a plain browser tab can reach it. The
    token is never printed to the console and .env.local is git-ignored.

    Under `npm run tauri dev` you do not need this script: the Rust shell spawns the
    backend itself. This path exists so the UI can also be developed in a browser.

    This script never starts, stops or restarts Strata (ADR-010).
#>
[CmdletBinding()]
param(
    [switch]$BackendOnly,
    [switch]$SkipSync
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$backendDir = Join-Path $root 'backend'
$appDir = Join-Path $root 'app'
$envFile = Join-Path $appDir '.env.local'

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
        # --inexact for the reason spelled out in dev-tauri.ps1: the default sync uninstalls the
        # optional speech extra, and the weights stay on disk to be told they are unusable.
        uv sync --quiet --inexact
        if ($LASTEXITCODE -ne 0) { throw "uv sync failed ($LASTEXITCODE)" }
    }
    finally { Pop-Location }
}

# ---------------------------------------------------------------- backend
# The page's origin is the dev server's, and the backend sits on an ephemeral port, so the
# session exchange is cross-origin: unless the backend is told this origin it refuses the
# browser outright (ADR-014). Read the port from vite.config.ts so the two cannot drift —
# the port moved once during M1 validation and the mismatch surfaced only as a dead link.
$viteConfig = Join-Path $appDir 'vite.config.ts'
$devPort = 5180
if (Test-Path $viteConfig) {
    $match = [regex]::Match((Get-Content -Raw -Path $viteConfig), 'port:\s*(\d+)')
    if ($match.Success) { $devPort = [int]$match.Groups[1].Value }
}
$devOrigin = "http://127.0.0.1:$devPort"

# Spawn the venv interpreter directly when there is one. `uv run` is a wrapper, and on
# Windows killing a wrapper does not kill the python child underneath it — an orphaned
# backend would keep holding the loopback port and the session token after this script
# exits. Measured during M1 validation.
$venvPython = if ($IsWindows) {
    Join-Path $backendDir '.venv\Scripts\python.exe'
} else {
    Join-Path $backendDir '.venv\bin\python'
}

$psi = [System.Diagnostics.ProcessStartInfo]::new()
if (Test-Path $venvPython) {
    $psi.FileName = $venvPython
    $backendArgs = @('-m', 'maximus', 'serve', '--port', '0')
}
else {
    Write-Warning "no venv at $venvPython — falling back to 'uv run', whose child this script cannot kill."
    $psi.FileName = 'uv'
    $backendArgs = @('run', 'maximus', 'serve', '--port', '0')
}
$backendArgs += @('--allow-origin', $devOrigin)
# The finally block below kills the backend politely, and that works as long as this script
# gets to run it. It does not get to when the terminal is closed or the host is killed, and
# this launcher has the same exposure the Tauri shell has: an orphaned backend holding a
# loopback port and a live session token. $PID is this script's own process, so the backend
# stops when this one stops existing, by whichever route.
$backendArgs += @('--watch-parent', $PID)
foreach ($arg in $backendArgs) { $psi.ArgumentList.Add($arg) }   # ArgumentList has no AddRange

# Dev conversations belong in the repo, not in %LOCALAPPDATA%\Maximus where the packaged app
# will keep the user's real history. Set MAXIMUS_DATA_DIR yourself to override.
if (-not $env:MAXIMUS_DATA_DIR) {
    $psi.EnvironmentVariables['MAXIMUS_DATA_DIR'] = Join-Path $root 'data'
}

$psi.WorkingDirectory = $backendDir
$psi.UseShellExecute = $false
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $false   # backend logs go straight to this terminal
$psi.CreateNoWindow = $true

$backend = [System.Diagnostics.Process]::Start($psi)
$handshake = $null

try {
    while (-not $backend.StandardOutput.EndOfStream) {
        $line = $backend.StandardOutput.ReadLine()
        if ($line -and $line.TrimStart().StartsWith('{')) { $handshake = $line; break }
    }

    if (-not $handshake) { throw 'the backend exited before reporting its port' }

    $info = $handshake | ConvertFrom-Json
    if (-not $info.port -or -not $info.token) { throw 'handshake was missing port or token' }

    @(
        '# written by scripts/dev.ps1 — contains a per-launch session token. Do not commit.'
        "VITE_MAXIMUS_PORT=$($info.port)"
        "VITE_MAXIMUS_TOKEN=$($info.token)"
    ) | Set-Content -Path $envFile -Encoding utf8

    Write-Host "maximus    : backend on 127.0.0.1:$($info.port) (protocol v$($info.protocol))" -ForegroundColor DarkGray
    Write-Host "          : session written to $envFile" -ForegroundColor DarkGray

    if ($BackendOnly) {
        Write-Host 'backend only — press Ctrl+C to stop.' -ForegroundColor Cyan
        $backend.WaitForExit()
    }
    else {
        # Run npm in this shell rather than via ProcessStartInfo: the child then shares
        # this terminal's stdin/stdout, so Vite's own output and Ctrl+C both reach you.
        Write-Host "frontend  : vite on $devOrigin (Ctrl+C stops both)" -ForegroundColor Cyan
        Push-Location $appDir
        try {
            & npm.cmd run dev
            $frontendExit = $LASTEXITCODE
            if ($frontendExit -ne 0) { Write-Warning "vite exited with $frontendExit" }
        }
        finally {
            Pop-Location
        }
    }
}
finally {
    if ($backend -and -not $backend.HasExited) {
        $backend.Kill()
        $backend.WaitForExit(5000) | Out-Null
    }
    # The session file names a port that just died and a token that is now worthless.
    # Leaving it behind makes the next launch — a Tauri dev window, which gets its endpoint
    # injected instead — try the dead endpoint first and log a refused connection. Measured
    # during M1 validation.
    Remove-Item -Path $envFile -ErrorAction SilentlyContinue
    Write-Host 'backend stopped; session file removed.' -ForegroundColor DarkGray
}
