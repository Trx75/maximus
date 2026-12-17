<#
.SYNOPSIS
    Fills dist\.tools\uv with the copy of uv a bundle ships for its own tool-server bundles.

.DESCRIPTION
    The tool panel installs `.mcpb` bundles (ADR-154), and a bundle whose manifest says server
    type `uv` needs a uv on the machine it lands on: `maximus\mcp\bundles.py::find_uv` looks at
    `tools\uv\uv.exe` first and a uv on `PATH` second, and refuses the install with a sentence
    when it finds neither. Without this fetcher that half of the feature only ever worked on the
    machine that built the bundle. So the bundle carries the binary, the way it already carries
    node.exe and ffmpeg - this milestone asked for it in as many words.

    The rules are the ones every other fetched thing in this tree follows, and they come from
    scripts\fetch-mcp-env.ps1 and scripts\make-installer.ps1:

      - This script is the only place the download happens. scripts\package.ps1 *copies* the
        result into the bundle and refuses a build machine that has not run this one first. A
        packaging run that quietly fetched 15 MB would be a build whose output nobody can name.
      - One exact artefact, pinned by three things at once: the release tag (a plain version tag,
        whose assets are not replaced), the sha256 of the zip, and the version banner the binary
        itself prints. A mismatch is a refusal that leaves the bytes on disk to be looked at.
      - Nothing is installed. No PATH entry, no registry key, no machine-wide uv. The files go
        into dist\.tools\uv and stay there until package.ps1 copies them.

    `uvx.exe` and `uvw.exe` are in the archive and are not staged. Nothing in this product calls
    either one: the only uv invocation in the backend is `maximus\mcp\bundles.py`, whose launch
    line for a uv-type bundle is `uv run`, and `find_uv` names `uv.exe` and nothing else.

    **Why the licence texts are fetched separately.** uv is dual-licensed Apache-2.0 OR MIT and
    the release zip carries neither text - it holds three executables and nothing else. What has
    to travel with the binaries is the licence the recipient chooses under, so the fetcher also
    pulls `LICENSE-APACHE` and `LICENSE-MIT` from the same tag and stages them beside the exe.

    **What the pin is, honestly.** Unlike fetch-ffmpeg.ps1, whose sha256 is what one machine
    measured because BtbN publishes no checksum, this release publishes its own checksum asset,
    `uv-x86_64-pc-windows-msvc.zip.sha256`, beside the zip. The sha256 below is that asset's
    value, read from it on 2026-11-07: an upstream attestation, not a self-measurement, and the
    fetcher re-reads the asset on every run so the pin and the release are checked against each
    other rather than against memory. It is still cross-checked against the banner the binary
    prints, because a checksum says *these bytes hash to this number* and only the banner says
    *these bytes are uv 0.13.7*. The two licence hashes are the weaker kind - self-measured on
    2026-11-07 from the files the tag served - and are stated as such.

.PARAMETER Force
    Throw the staged copy away and build it again even when it already answers with the pinned
    banner.
#>
[CmdletBinding()]
param(
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

# --- the pin ------------------------------------------------------------------------------
# The tag is a version tag, not `latest`: the assets under a version tag are not replaced, so a
# URL naming it serves the same bytes on every run and the hash below only has to be right once.
$Tag      = '0.13.7'
$Asset    = 'uv-x86_64-pc-windows-msvc.zip'
$Url      = "https://github.com/astral-sh/uv/releases/download/$Tag/$Asset"
# The value of uv-x86_64-pc-windows-msvc.zip.sha256, the checksum asset the release publishes
# beside the zip (read from it, and from the GitHub API's report of this asset, on 2026-11-07).
# The fetcher downloads that asset and checks it against this line, so a pin that drifted from
# upstream fails the same way a bad download does.
$Sha256   = '0cdc5b38fe5a8168ed6a25814f5ba43c21d313dd3187314fccb37b7cec46e021'
$ZipBytes = 15236317
# The line `uv.exe --version` prints. Checked because it is the artefact's own name for itself:
# it carries the commit and the build date, and 316c827e0 is what the 0.13.7 tag pointed at when
# this pin was taken (cross-checked against the GitHub API on 2026-11-07), so it catches a staged
# tree that was filled from a different build even when the zip hash was never recomputed.
$Banner   = 'uv 0.13.7 (316c827e0 2026-11-03 x86_64-pc-windows-msvc)'
# The two licence texts, fetched from the tag itself because the zip carries none. These hashes
# are self-measured on 2026-11-07 from the bytes raw.githubusercontent.com served for this tag -
# upstream attests the binary, not these files.
$LicenceBase = "https://raw.githubusercontent.com/astral-sh/uv/$Tag/"
$LicenceSha256 = [ordered]@{
    'LICENSE-APACHE' = 'c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4'
    'LICENSE-MIT'    = '860e3d7a86b84e6a7012c7a635fc64df475cebc6cce34dfeb73a5982ec58176c'
}

# Where things live. `uv` is what package.ps1 copies; `download` is the same cache directory
# make-installer.ps1 uses for the compiler, and `unpacked` is a directory of its own, emptied
# first, because an archive is untrusted data and a file planted beside it must not be picked up
# by the copy below.
$stageDir  = Join-Path $root 'dist\.tools\uv'
$dlDir     = Join-Path $root 'dist\.tools\download'
$unpackDir = Join-Path $root 'dist\.tools\uv-unpacked'
$zipPath   = Join-Path $dlDir $Asset

function Step([string]$text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Ok([string]$text)   { Write-Host "  ok    $text" -ForegroundColor DarkGreen }
function Note([string]$text) { Write-Host "  note  $text" -ForegroundColor Yellow }
function Fail([string]$text) { Write-Host "  FAIL  $text" -ForegroundColor Red }

# One fetched file, into the cache, curl when there is a curl - the shape fetch-ffmpeg.ps1 uses
# inline; here it is a function because four files arrive, and an inline block four times over is
# four blocks that can drift apart.
function Fetch([string]$url, [string]$dest) {
    if (Test-Path -LiteralPath $dest) {
        Write-Host "  cached: $dest"
        return
    }
    Write-Host "  fetching $url"
    New-Item -ItemType Directory -Force $dlDir | Out-Null
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & $curl.Source -sSL --fail --retry 3 -o $dest $url
        if ($LASTEXITCODE -ne 0) { Fail "curl exited $LASTEXITCODE for $url"; exit 1 }
    }
    else {
        Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing
    }
}

# --- already done? ------------------------------------------------------------------------
$stagedExe = Join-Path $stageDir 'uv.exe'
if ((Test-Path -LiteralPath $stagedExe) -and -not $Force) {
    Step "already staged: $stageDir"
    $existing = @(& $stagedExe --version 2>&1 | Select-Object -First 1)
    if ($existing.Count -eq 1 -and $existing[0] -eq $Banner) {
        Ok "uv at $stageDir already answers with the pinned banner"
        Write-Host "  pass -Force to fetch it again"
        exit 0
    }
    Fail "the staged copy answers with something other than the pinned banner - re-fetching"
    Write-Host "  expected $Banner"
    if ($existing.Count -gt 0) { Write-Host "  got      $($existing[0])" }
}

# --- fetch -------------------------------------------------------------------------------
Step "fetch: $Asset"
Fetch $Url $zipPath
Fetch "$Url.sha256" "$zipPath.sha256"
foreach ($name in $LicenceSha256.Keys) {
    Fetch ($LicenceBase + $name) (Join-Path $dlDir $name)
}

# --- verify, before anything is unpacked --------------------------------------------------
Step 'verify: the pinned sha256'
# The release's own checksum asset names the hash it expects, first token on the line. Read it
# first: if upstream and the pin disagree, neither the download nor this file is trustworthy.
$assetLine = (Get-Content -LiteralPath "$zipPath.sha256" -TotalCount 1)
$assetHash = ((@($assetLine -split '\s+')) | Where-Object { $_ })[0].ToLower()
if ($assetHash -ne $Sha256) {
    Fail 'the release checksum asset and the pin disagree - one of them is not what it claims'
    Write-Host "  pin               $Sha256"
    Write-Host "  $Asset.sha256 $assetHash"
    Write-Host "  nothing was unpacked; the bytes are left in $dlDir to be looked at."
    exit 1
}
Ok "$Asset.sha256 names the pinned hash"
$actualBytes = (Get-Item -LiteralPath $zipPath).Length
$hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLower()
if ($hash -ne $Sha256) {
    Fail 'the downloaded archive does not match the pinned hash'
    Write-Host "  expected $Sha256"
    Write-Host "  got      $hash"
    Write-Host "  nothing was unpacked, and $zipPath is left in place so the bytes can be looked at."
    Write-Host '  If the pinned build is genuinely stale, change the pin here on purpose.'
    exit 1
}
Ok "sha256 $hash matches the pinned value and the release's own checksum asset"
if ($actualBytes -ne $ZipBytes) {
    # A second, independent identifier for the same artefact: the byte count the GitHub API
    # reported for this asset when the pin was taken.
    Fail "the archive is $actualBytes bytes; the pin says $ZipBytes"
    exit 1
}
Ok "$actualBytes bytes, which is what the release asset reported when this pin was taken"
foreach ($name in $LicenceSha256.Keys) {
    $licHash = (Get-FileHash -LiteralPath (Join-Path $dlDir $name) -Algorithm SHA256).Hash.ToLower()
    if ($licHash -ne $LicenceSha256[$name]) {
        Fail "$name does not match its pinned hash"
        Write-Host "  expected $($LicenceSha256[$name])"
        Write-Host "  got      $licHash"
        exit 1
    }
    Ok "$name sha256 $licHash matches the pinned value"
}

# --- unpack, into a directory of its own --------------------------------------------------
Step "unpack: $Asset"
if (Test-Path -LiteralPath $unpackDir) { Remove-Item -LiteralPath $unpackDir -Recurse -Force }
New-Item -ItemType Directory -Force $unpackDir | Out-Null
Expand-Archive -LiteralPath $zipPath -DestinationPath $unpackDir
# The archive is flat: uv.exe sits at its top level, no bin\ inside a named directory the way
# fetch-ffmpeg.ps1 reaches through.
$uvUnpacked = Join-Path $unpackDir 'uv.exe'
if (-not (Test-Path -LiteralPath $uvUnpacked)) { Fail "no uv.exe at the top level of the archive"; exit 1 }

# --- stage ------------------------------------------------------------------------------
Step "stage: $stageDir"
if (Test-Path -LiteralPath $stageDir) { Remove-Item -LiteralPath $stageDir -Recurse -Force }
New-Item -ItemType Directory -Force $stageDir | Out-Null
# uv.exe and nothing else from the archive: uvx.exe and uvw.exe are in it and are not called by
# anything in this product - bundles.py runs `uv run` and find_uv names uv.exe. The two licence
# texts come along because the binaries arrive with no licence of their own.
Copy-Item -LiteralPath $uvUnpacked (Join-Path $stageDir 'uv.exe')
foreach ($name in $LicenceSha256.Keys) {
    Copy-Item -LiteralPath (Join-Path $dlDir $name) (Join-Path $stageDir $name)
}

# The licence texts are only half of what has to travel: the recipient also has to be able to get
# the source and see which build these bytes are. Named in the bundle rather than only in this
# script, because the bundle is what reaches a person who never ran this script.
@(
    'uv - the copy this bundle carries, and how to check it'
    ''
    "banner     $Banner"
    "fetched    $Url"
    "release    $Tag (a version tag; the assets under it are not replaced)"
    "sha256     $Sha256"
    '           (the value of uv-x86_64-pc-windows-msvc.zip.sha256, the checksum asset the'
    '           release publishes beside the zip; the fetcher re-reads that asset on every run)'
    "zip bytes  $ZipBytes"
    'licence    uv is dual-licensed under the Apache License, Version 2.0 or the MIT license, at'
    '           the recipient''s choice. The two texts are LICENSE-APACHE and LICENSE-MIT beside'
    '           this file, and they travel with the bundle.'
    'source     uv is Astral''s Python package manager, https://github.com/astral-sh/uv at tag'
    "           $Tag - commit 316c827e0, the short hash the banner above records and what that"
    '           tag pointed at when this pin was taken (cross-checked against the GitHub API on'
    '           2026-11-07). The release zip carries no licence text, which is why the two files'
    '           named above were fetched from the tag and their hashes pinned here - self-'
    '           measured, upstream attests the binary and not those files.'
    'staged     uv.exe only. The archive also holds uvx.exe and uvw.exe; nothing in this product'
    '           calls them. The only uv this product runs is the one maximus\mcp\bundles.py'
    '           finds for a uv-type tool-server bundle, and its launch line is "uv run".'
    ''
    'This file is written by scripts\fetch-uv.ps1 and copied into the bundle by'
    'scripts\package.ps1. The measurements above were taken on this machine on 2026-11-07.'
) | Set-Content -LiteralPath (Join-Path $stageDir 'PROVENANCE.txt') -Encoding ascii

$stagedBytes = (Get-ChildItem -LiteralPath $stageDir -Recurse -File | Measure-Object Length -Sum).Sum
Ok ("{0} files, {1:N0} bytes staged" -f @(Get-ChildItem -LiteralPath $stageDir -File).Count, [double]$stagedBytes)

# --- ask the binary about itself ----------------------------------------------------------
Step "check: the staged binary, on this machine"
$first = @(& $stagedExe --version 2>&1 | Select-Object -First 1)
if ($first.Count -ne 1 -or $first[0] -ne $Banner) {
    Fail 'the staged uv does not print the pinned banner'
    Write-Host "  expected $Banner"
    if ($first.Count -gt 0) { Write-Host "  got      $($first[0])" }
    exit 1
}
Ok $Banner

# The one thing about this build that the product actually depends on: the `run` subcommand and
# the `--directory` flag, which are the whole of bundles.py's launch line for a uv-type bundle
# (`uv run --directory <unpacked bundle> <entry_point>`). `--help` prints and does nothing else:
# no project is resolved, no interpreter is downloaded, nothing touches the network.
$runHelp = & $stagedExe run --help 2>&1 | Out-String
if ($runHelp -notmatch '--directory') {
    Fail 'this uv has no "run --directory", which is the line bundles.py runs a uv-type bundle with'
    exit 1
}
Ok 'uv run --directory is in this build'

Remove-Item -LiteralPath $unpackDir -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "`n  staged at $stageDir - scripts\package.ps1 copies it into tools\uv."
exit 0
