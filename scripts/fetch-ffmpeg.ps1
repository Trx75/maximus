<#
.SYNOPSIS
    Fills dist\.tools\ffmpeg with the copy of ffmpeg a bundle ships for its own microphone.

.DESCRIPTION
    No build of this recipe ever carried an ffmpeg. That was a standing risk, written down on
    2026-10-23 (ADR-084): a portable bundle landed on a machine with no ffmpeg, the microphone
    stayed dead, and the only sentence explaining it was a log line inside a data directory. What
    that milestone did was *instructions* - readme section 2 and 7, and a line in start.ps1
    naming the copy it found. This is the other half: the bundle carries the binary.

    The rules are the ones every other fetched thing in this tree follows, and they come from
    scripts\fetch-mcp-env.ps1 and scripts\make-installer.ps1:

      - This script is the only place the download happens. scripts\package.ps1 *copies* the
        result into the bundle and refuses a build machine that has not run this one first. A
        packaging run that quietly fetched 155 MB would be a build whose output nobody can name.
      - One exact artefact, pinned by three things at once: the release tag (a dated
        `autobuild-...` tag, which is immutable, unlike the `latest` tag whose assets are replaced
        every day), the sha256 of the zip, and the version banner the binary itself prints. A
        mismatch is a refusal that leaves the bytes on disk to be looked at.
      - Nothing is installed. No PATH entry, no registry key, no machine-wide ffmpeg. The files go
        into dist\.tools\ffmpeg and stay there until package.ps1 copies them.

    **Why this build of ffmpeg, out of the ones available.** BtbN's FFmpeg-Builds publishes four
    win64 variants per date. Two are GPL (`--enable-gpl`, libx264/x265/xvid) and two are LGPL with
    those components disabled; the capture path needs `dshow`, `pcm_s16le` and the `s16le` muxer,
    all native to ffmpeg, so nothing here pays for a GPL component and the LGPL pair is the one
    to ship - the obligation stays "ship the licence text, the exact build and a pointer to the
    source" rather than "ship object files". Of the LGPL pair, the *shared* variant is staged
    rather than the static one: LGPL is satisfied by dynamic linking, and the DLLs staged beside
    the exe *are* the library in object-code form, which is the form a recipient can relink. The
    static build would also be a single 155 MB file instead of eight, for no gain.

    `ffplay.exe` and `ffprobe.exe` are in the archive and are not staged. Nothing in this product
    calls either one; the only ffmpeg invocation in the backend is voice/capture.py.

    **What the pin is, honestly.** These releases publish no checksum asset, so the sha256 below is
    not an upstream attestation - it is what this machine measured on 2026-11-03 from the bytes
    that URL served, cross-checked against the banner the binary prints and against the byte count
    the GitHub API reported for the asset (76,576,512, matched). That is a weaker claim than
    `requirements-mcp.txt`'s hashes, which come from PyPI, and it is stated here rather than
    smoothed over. The way to strengthen it is to fetch the same asset from a second machine and
    compare, which nobody has done.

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
# The tag is a dated autobuild, not `latest`: `latest` is a moving tag whose assets are replaced
# on every build, so a URL naming it can serve different bytes on two runs and the hash below
# would be the only thing noticing.
$Tag      = 'autobuild-2026-11-03-12-50'
$Asset    = 'ffmpeg-n9.0.2-45-g1e65c6cd5d-win64-lgpl-shared-9.0.zip'
$Archive  = $Asset -replace '\.zip$', ''
$Url      = "https://github.com/BtbN/FFmpeg-Builds/releases/download/$Tag/$Asset"
$Sha256   = 'be035a7f1763fdab8430949bed65eab94dc91cbdea1d03607e4ac5403e73ce76'
$ZipBytes = 76576512
# The first line `ffmpeg.exe -version` prints. Checked because it is the artefact's own name for
# itself: it carries the git revision and the build date, so it catches a staged tree that was
# filled from a different build even when the zip hash was never recomputed.
$Banner   = 'ffmpeg version n9.0.2-45-g1e65c6cd5d-20261103 Copyright (c) 2000-2026 the FFmpeg developers'

# Where things live. `ffmpeg` is what package.ps1 copies; `download` is the same cache directory
# make-installer.ps1 uses for the compiler, and `unpacked` is a directory of its own, emptied
# first, because an archive is untrusted data and a file planted beside it must not be picked up
# by the copy below.
$stageDir  = Join-Path $root 'dist\.tools\ffmpeg'
$dlDir     = Join-Path $root 'dist\.tools\download'
$unpackDir = Join-Path $root 'dist\.tools\ffmpeg-unpacked'
$zipPath   = Join-Path $dlDir $Asset

function Step([string]$text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Ok([string]$text)   { Write-Host "  ok    $text" -ForegroundColor DarkGreen }
function Note([string]$text) { Write-Host "  note  $text" -ForegroundColor Yellow }
function Fail([string]$text) { Write-Host "  FAIL  $text" -ForegroundColor Red }

# --- already done? ------------------------------------------------------------------------
$stagedExe = Join-Path $stageDir 'ffmpeg.exe'
if ((Test-Path -LiteralPath $stagedExe) -and -not $Force) {
    Step "already staged: $stageDir"
    $existing = @(& $stagedExe -version 2>&1 | Select-Object -First 1)
    if ($existing.Count -eq 1 -and $existing[0] -eq $Banner) {
        Ok "ffmpeg at $stageDir already answers with the pinned banner"
        Write-Host "  pass -Force to fetch it again"
        exit 0
    }
    Fail "the staged copy answers with something other than the pinned banner - re-fetching"
    Write-Host "  expected $Banner"
    if ($existing.Count -gt 0) { Write-Host "  got      $($existing[0])" }
}

# --- fetch -------------------------------------------------------------------------------
Step "fetch: $Asset"
if (-not (Test-Path -LiteralPath $zipPath)) {
    New-Item -ItemType Directory -Force $dlDir | Out-Null
    Write-Host "  fetching $Url"
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & $curl.Source -sSL --fail --retry 3 -o $zipPath $Url
        if ($LASTEXITCODE -ne 0) { Fail "curl exited $LASTEXITCODE"; exit 1 }
    }
    else {
        Invoke-WebRequest -Uri $Url -OutFile $zipPath -UseBasicParsing
    }
}
else {
    Write-Host "  cached: $zipPath"
}

# --- verify, before anything is unpacked --------------------------------------------------
Step "verify: the pinned sha256"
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
Ok "sha256 $hash matches the pinned value"
if ($actualBytes -ne $ZipBytes) {
    # A second, independent identifier for the same artefact: the byte count the GitHub API
    # reported for this asset when the pin was taken.
    Fail "the archive is $actualBytes bytes; the pin says $ZipBytes"
    exit 1
}
Ok "$actualBytes bytes, which is what the release asset reported when this pin was taken"

# --- unpack, into a directory of its own --------------------------------------------------
Step "unpack: $Archive"
if (Test-Path -LiteralPath $unpackDir) { Remove-Item -LiteralPath $unpackDir -Recurse -Force }
New-Item -ItemType Directory -Force $unpackDir | Out-Null
Expand-Archive -LiteralPath $zipPath -DestinationPath $unpackDir
$binDir = Join-Path $unpackDir (Join-Path $Archive 'bin')
if (-not (Test-Path -LiteralPath $binDir)) { Fail "no bin\ inside the archive at $binDir"; exit 1 }

# --- stage ------------------------------------------------------------------------------
Step "stage: $stageDir"
if (Test-Path -LiteralPath $stageDir) { Remove-Item -LiteralPath $stageDir -Recurse -Force }
New-Item -ItemType Directory -Force $stageDir | Out-Null
# ffmpeg.exe and the DLLs it links against, and nothing else from bin\: ffplay.exe and
# ffprobe.exe are in the archive and are not called by anything in this product.
$staged = @('ffmpeg.exe') + @(Get-ChildItem -LiteralPath $binDir -Filter '*.dll' | ForEach-Object { $_.Name })
foreach ($name in $staged) {
    Copy-Item -LiteralPath (Join-Path $binDir $name) (Join-Path $stageDir $name)
}
$licence = Join-Path $unpackDir (Join-Path $Archive 'LICENSE.txt')
if (-not (Test-Path -LiteralPath $licence)) { Fail 'the archive carries no LICENSE.txt'; exit 1 }
Copy-Item -LiteralPath $licence (Join-Path $stageDir 'LICENSE.txt')

# The LGPL text is only half of what has to travel: the recipient also has to be able to get the
# library in source form and see which build these bytes are. Named in the bundle rather than
# only in this script, because the bundle is what reaches a person who never ran this script.
@(
    'ffmpeg - the copy this bundle carries, and how to check it'
    ''
    "build      $Archive"
    "banner     $Banner"
    "fetched    $Url"
    "release    $Tag (a dated autobuild tag; the assets under it are not replaced)"
    "sha256     $Sha256"
    "zip bytes  $ZipBytes"
    'licence    GNU Lesser General Public License, version 3 or later. The full text is in'
    '           LICENSE.txt beside this file, and it travels with the bundle.'
    'source     The library in source form is FFmpeg, https://git.ffmpeg.org/ffmpeg.git at'
    '           revision 1e65c6cd5d (the n9.0.2 branch plus 45 commits, which is what the build'
    '           name above records), built by https://github.com/BtbN/FFmpeg-Builds whose build'
    '           scripts and toolchain definitions are published in that same repository.'
    'staged     ffmpeg.exe and the DLLs it links against. ffplay.exe and ffprobe.exe were left'
    '           out: nothing in this product calls them. The DLLs are the library in object-code'
    '           form, which is what the licence asks to be conveyed alongside a combined work.'
    ''
    'This file is written by scripts\fetch-ffmpeg.ps1 and copied into the bundle by'
    'scripts\package.ps1. The hash above was measured on the machine that took the pin, on'
    '2026-11-03; these releases publish no checksum asset of their own.'
) | Set-Content -LiteralPath (Join-Path $stageDir 'PROVENANCE.txt') -Encoding ascii

$stagedBytes = (Get-ChildItem -LiteralPath $stageDir -Recurse -File | Measure-Object Length -Sum).Sum
Ok ("{0} files, {1:N0} bytes staged" -f @(Get-ChildItem -LiteralPath $stageDir -File).Count, [double]$stagedBytes)

# --- ask the binary about itself ----------------------------------------------------------
Step "check: the staged binary, on this machine"
$first = @(& $stagedExe -version 2>&1 | Select-Object -First 1)
if ($first.Count -ne 1 -or $first[0] -ne $Banner) {
    Fail 'the staged ffmpeg does not print the pinned banner'
    Write-Host "  expected $Banner"
    if ($first.Count -gt 0) { Write-Host "  got      $($first[0])" }
    exit 1
}
Ok $Banner

# The one thing about this build that the product actually depends on: dshow as an input, and the
# two lines voice/capture.py's regular expression reads. This enumerates devices; it opens no
# stream, so it asks nothing of a microphone and records nothing.
$dshow = & $stagedExe -hide_banner -f dshow -list_devices true -i dummy 2>&1 | Out-String
if ($dshow -match 'Unknown input format') {
    Fail 'this ffmpeg has no dshow input, so it cannot capture a microphone at all'
    exit 1
}
$audioLines = @($dshow -split "`n" | Where-Object { $_ -match '\(audio\)' })
if ($audioLines.Count -eq 0) {
    Note 'dshow answered with no audio devices - fine on a machine with no microphone, and the'
    Note 'bundle is for other machines; the staged binary is not what this line is measuring.'
}
else {
    Ok ("dshow lists {0} audio device(s): {1}" -f $audioLines.Count, (($audioLines |
        ForEach-Object { if ($_ -match '"([^"]+)"') { $matches[1] } }) -join ', '))
}
# The encoder and the muxer voice/capture.py names on its command line. Checked separately
# because they are separate lists in ffmpeg, and a build can have one without the other.
$encoders = & $stagedExe -hide_banner -encoders 2>&1 | Out-String
if ($encoders -notmatch 'pcm_s16le\s') {
    Fail 'this ffmpeg has no pcm_s16le encoder, which the capture path asks for by name'
    exit 1
}
Ok 'pcm_s16le is in this build'
$muxers = & $stagedExe -hide_banner -muxers 2>&1 | Out-String
if ($muxers -notmatch '\ss16le\s') {
    Fail 'this ffmpeg has no s16le muxer, which is the format the capture path pipes'
    exit 1
}
Ok 'the s16le muxer is in this build'

Remove-Item -LiteralPath $unpackDir -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "`n  staged at $stageDir - scripts\package.ps1 copies it into tools\ffmpeg."
exit 0
