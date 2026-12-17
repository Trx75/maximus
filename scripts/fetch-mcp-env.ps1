<#
.SYNOPSIS
    Fills dist\.tools\mcp\python with the Python environment a bundle carries for its one
    shipped tool server.

.DESCRIPTION
    A packaged Maximus ships one tool server as a switched-off default - windows-mcp (ADR-095;
    the second one that used to ride this environment, google-search, left the product on the
    person's word on 2026-11-14, ADR-183). The row names an exact version, and in a build that
    had nothing
    else to run it with that meant `uvx`, which a fresh Windows machine does not have: the
    row would sit red on the panel, and on a machine that does have uv the first switch-on
    would download the package from PyPI and run it. A pin is not a runtime.

    So the bundle carries a runtime: a standalone CPython with the package installed into its
    own site-packages, which scripts\package.ps1 -McpTools *copies* into tools\mcp\python. This
    script is the only place that fetch happens, for the same reason scripts\make-installer.ps1
    is the only place the NSIS compiler is fetched: package.ps1 refuses to start a network
    fetch and says so, and a build that silently downloads is a build whose output nobody can
    name.

    What this script does:

      - Fetches one exact CPython - 3.14.3 by default, because windows-mcp 0.8.8 depends on
        Python>=3.14 and a floating patch version is a bundle that changes when nothing in this
        repository did. uv verifies the download against python-build-standalone's own checksums.
      - Installs backend\requirements-mcp.txt into it with --require-hashes. Every package in
        that lock has its sha256 written down, so a package that changed upstream between the
        resolution and this build is a failure here rather than a bundle carrying a tool list
        nobody classified.
      - Checks the two headline versions three ways: what requirements-mcp.in says, what
        maximus.mcp.own.required_version() says the rows pin, and what the installed
        .dist-info directories say. All three have to agree.
      - Imports both packages with the fetched interpreter and prints what they report. That is
        not a handshake - starting the servers and counting the tools they advertise is
        scripts\portable-probe.mjs's job, against the copy the bundle actually ships.

    What it does not do:

      - It writes nothing outside dist\.tools\mcp\python. No venv, no PATH, no registry, no
        per-user Python install. A venv would not work anyway: pyvenv.cfg records the absolute
        path of the interpreter it was built from and the Scripts\*.exe launchers hardcode their
        own location, so a copied venv is a broken venv. The packages go into the standalone
        interpreter's own site-packages, which is relocatable - measured by copying the tree to
        another path and starting both servers out of the copy.
      - It is never run by the application. Nothing in the backend installs a package; that is
        ADR-022's rule, and it is the reason this file exists instead of a first-run installer.

.PARAMETER PythonVersion
    The exact CPython to fetch. Default 3.14.3.

.PARAMETER Force
    Throw the existing environment away and build it again. Without it, an environment that
    already carries the right versions is left alone and the script says so.
#>
[CmdletBinding()]
param(
    [string]$PythonVersion = '3.14.3',
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

# --- where things live ------------------------------------------------------------------
$mcpTools   = Join-Path $root 'dist\.tools\mcp'
$pythonRoot = Join-Path $mcpTools 'python'
$lock       = Join-Path $root 'backend\requirements-mcp.txt'
$source     = Join-Path $root 'backend\requirements-mcp.in'

if (-not (Test-Path $lock)) {
    throw "no lock file at $lock - regenerate it: uv pip compile --generate-hashes --python-version 3.14 backend\requirements-mcp.in -o backend\requirements-mcp.txt"
}

$uv = Get-Command uv.exe -ErrorAction SilentlyContinue
if (-not $uv) { $uv = Get-Command uv -ErrorAction SilentlyContinue }
if (-not $uv) {
    throw "uv is not on PATH. This script fetches a CPython and a locked set of packages, and uv is the tool that does it; the application itself never does."
}

# --- the pins, read from both places that hold them --------------------------------------
# requirements-mcp.in is what the lock was resolved from; own.py is what the rows on the panel
# pin. bundled.bundled_server() refuses to run out of a bundle whose versions do not match the
# rows, so an environment built from a lock that had drifted would be a bundle that silently
# cannot be used. Checking it here turns that into a build failure with both values in the
# sentence.
$pins = @{}
foreach ($line in Get-Content $source) {
    if ($line -match '^windows-mcp==([0-9][0-9A-Za-z.\-]*)\s*$') {
        $pins['windows-mcp'] = $Matches[1]
    }
}
if ($pins.Count -ne 1) {
    throw "$source names $($pins.Count) of the one package this environment is for: $(($pins.Keys | Sort-Object) -join ', ')"
}

$backend = Join-Path $root 'backend'
$declared = & uv run --no-sync --project $backend python -I -c "from maximus.mcp.own import required_version as r; print(r('windows-mcp'))"
if ($LASTEXITCODE -ne 0) { throw "reading the pins out of maximus.mcp.own failed with exit $LASTEXITCODE" }
# `@(...)` before the index: a native command that answers exactly ONE line comes back as a
# bare String, and `[0]` on a String is its first CHARACTER. Until ADR-183 this capture held two
# lines and was always an array; the same trap bit scripts\package.ps1's copy of this line on the
# first 0.4.1 build (2026-11-14), where it made the banner say `pins 0` for `0.8.8`. Measured here
# before the fix: type String, `[0]` = `0`.
$declaredPins = @{ 'windows-mcp' = (@($declared)[0] | Out-String).Trim() }
foreach ($package in @('windows-mcp')) {
    if ($pins[$package] -ne $declaredPins[$package]) {
        throw "${package}: $source pins $($pins[$package]) and maximus\mcp\own.py pins $($declaredPins[$package]). Move both, or neither."
    }
}
Write-Host "pins agree: windows-mcp $($pins['windows-mcp'])"

# --- the interpreter ---------------------------------------------------------------------
# Contents of the directory uv creates go to tools\mcp\python, so the path a person's
# mcp_servers.json holds does not change when the patch version does.
if ($Force -and (Test-Path $pythonRoot)) {
    Write-Host "discarding $pythonRoot"
    Remove-Item -Recurse -Force $pythonRoot
}

# uv names the directory it creates after the version it *resolved*, and leaves a Windows
# junction under the name that was asked for: asking for 3.14 on 2026-10-26 produced
# `cpython-3.14.3-windows-x86_64-none` plus a junction called `cpython-3.14-windows-x86_64-none`
# pointing at it. One environment, two paths. Nothing here may treat the junction as the
# environment — scripts\package.ps1 counts the interpreters in this folder and refuses a build
# that holds two, and a copy that walks a link is a copy whose output depends on a link uv
# created on another day. So the search is for a real directory holding python.exe.
function Get-StagedInterpreters {
    @(Get-ChildItem $pythonRoot -Directory -Force -ErrorAction SilentlyContinue |
        Where-Object { -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
                       (Test-Path (Join-Path $_.FullName 'python.exe')) } |
        Sort-Object Name)
}

$pythonExe = $null
if (Test-Path (Join-Path $pythonRoot 'python.exe')) {
    $pythonExe = Join-Path $pythonRoot 'python.exe'
} else {
    $staged = Get-StagedInterpreters
    if ($staged.Count -gt 1) {
        throw "$pythonRoot holds $($staged.Count) interpreters ($($staged.Name -join ', ')) - one bundle carries one environment; delete the one you did not build from."
    }
    if ($staged.Count -eq 1) { $pythonExe = Join-Path $staged[0].FullName 'python.exe' }
}
if (-not $pythonExe) {
    Write-Host "fetching CPython $PythonVersion into $pythonRoot"
    & uv python install $PythonVersion --install-dir $pythonRoot --no-bin --no-registry
    if ($LASTEXITCODE -ne 0) { throw "uv python install $PythonVersion failed with exit $LASTEXITCODE" }
    $staged = Get-StagedInterpreters
    if ($staged.Count -ne 1) {
        throw "uv reported success and left $($staged.Count) interpreters under $pythonRoot ($($staged.Name -join ', ')) - one of them, or none, is the one this build wants"
    }
    $pythonExe = Join-Path $staged[0].FullName 'python.exe'
}
& $pythonExe -I -c "import sys; print(sys.version)"
if ($LASTEXITCODE -ne 0) { throw "the fetched interpreter does not run" }

# --- the packages ------------------------------------------------------------------------
# --break-system-packages because this is a standalone interpreter uv manages, and uv refuses
# to modify one without being told it is allowed to. It is not a system Python and nothing else
# on this machine can see it: it is a directory under dist\.
Write-Host "installing the lock into $pythonExe"
& uv pip install --python $pythonExe --break-system-packages -r $lock --require-hashes
if ($LASTEXITCODE -ne 0) { throw "uv pip install -r $lock failed with exit $LASTEXITCODE" }

# --- what was actually written -----------------------------------------------------------
$sitePackages = Join-Path (Split-Path -Parent $pythonExe) 'Lib\site-packages'
foreach ($package in @('windows-mcp')) {
    $stem = $package -replace '-', '_'
    $found = @(Get-ChildItem $sitePackages -Directory -Filter "$stem-*.dist-info" | ForEach-Object Name)
    if ($found.Count -ne 1) {
        throw "${package}: expected exactly one $stem-*.dist-info in $sitePackages, found $($found.Count): $($found -join ', ')"
    }
    $version = ($found[0] -replace "^$stem-", '' -replace '\.dist-info$', '')
    if ($version -ne $pins[$package]) {
        throw "${package}: the environment carries $version and the rows pin $($pins[$package])"
    }
    Write-Host "  $package $version"
}

# An import is not a handshake, and it is not claimed as one: it proves the interpreter can
# load the package and that the versions they report about themselves are the locked ones.
& $pythonExe -I -c @"
import importlib.metadata as md
import mcp, windows_mcp
print('  mcp', md.version('mcp'))
print('  fastmcp', md.version('fastmcp'))
print('  imports ok')
"@
if ($LASTEXITCODE -ne 0) { throw "the fetched interpreter cannot import the locked packages" }

$bytes = (Get-ChildItem (Split-Path -Parent $pythonExe) -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Host ("environment ready: {0}" -f $pythonExe)
Write-Host ("  {0:N0} MB staged - package.ps1 copies it to tools\mcp\python" -f ($bytes / 1MB))
Write-Host 'next: .\scripts\package.ps1 -McpTools'
