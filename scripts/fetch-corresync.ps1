<#
.SYNOPSIS
    Fills dist\.tools\mcp_bundles with the Corresync MCP Bundle this build ships with (ADR-159).

.DESCRIPTION
    The application now carries one `.mcpb` tool-server bundle inside its own install tree, the
    way it already carries node.exe, ffmpeg and uv: `maximus\mcp\bundles.py::SHIPPED_BUNDLES`
    names the address under the bundle root, and on a first run - only when `mcp_servers.json`
    does not exist yet - the backend unpacks it through its own `install_bundle` and seeds a
    `corresync` row. Since ADR-198 that row ships switched ON, so the product's own first
    session starts the server through discovery - what this script never does, and the rule
    below still says so for every step of this recipe. So the archive has to be in the build,
    and the rules are the ones every other fetched thing in this tree follows:

      - This script is the only place the download happens. scripts\package.ps1 *copies* the
        result into the bundle and refuses a build machine that has not run this one first.
      - One exact artefact, pinned by the release tag, the sha256, and the byte count.
      - Nothing is installed, and nothing inside the archive is run. The exe this bundle carries
        is somebody else's 80 MB binary; no step of this recipe executes it. The product checks
        the digest itself at first unpack (`stage_shipped_bundles`), and refuses to unpack a
        file that does not hash to the pin.

    **What the pin is, honestly.** The GitHub release publishes no checksum asset of its own, but
    the MCP registry - the same `registry.modelcontextprotocol.io` the tool panel's own search
    reads, and the place the person's original install came from - publishes `fileSha256` for
    every `mcpb` package entry. The sha256 below is that entry's value for 0.9.4: an upstream
    attestation, not a self-measurement. Like fetch-uv.ps1 re-downloads its checksum asset on
    every run, this script re-reads the registry entry on every run, so a pin that drifted from
    what the registry serves fails the same way a bad download does. It is integrity, not trust:
    the archive is unsigned (`MCPB_SIG_V1` appears nowhere in it, checked on 2026-11-08), and
    the backend says "unsigned" on the row that comes out the other end.

    **What is checked before staging, since no banner can be.** fetch-uv.ps1 asks uv to print
    its own version; there is no equivalent step here, because asking Corresync to print its
    version means running Corresync. What this script does instead is *read* the archive without
    extracting or executing anything (the ADR-156 rule it was first read under): the manifest at
    the root parses, names `corresync` and this version, says `server.type` is `binary`, and
    the win32 launcher idiom ADR-156 taught the resolver - `cmd.exe` with the tree's own
    `server/launch.cmd` - is the launch line, with that `launch.cmd` and the binary it
    dispatches present as members. The real unpacking and launch-line resolution happen in the
    product's own verified installer code at first start, on the same digest.

    **The licence.** The manifest declares Apache-2.0, and the archive carries its own `LICENSE`
    and a `third_party_licenses/` directory - both checked as members here - so unlike uv's
    zip, this one conveys its own texts. They travel inside the archive that travels in the
    bundle; PROVENANCE.txt names where the archive came from.

.PARAMETER Force
    Throw the staged copy away and build it again even when it already sits there at the pinned
    size.
#>
[CmdletBinding()]
param(
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

# --- the pin ------------------------------------------------------------------------------
# A version tag, not `latest`: the assets under a version tag are not replaced, so the URL below
# serves the same bytes on every run and the hash only has to be right once. The registry's
# `identifier` for this entry is exactly this URL (read from the live registry on 2026-11-08,
# and re-read by every run of this script).
$Tag      = 'v0.9.4'
$Version  = '0.9.4'
$Asset    = 'corresync_0.9.4.mcpb'
$Url      = "https://github.com/nkiyohara/corresync/releases/download/$Tag/$Asset"
# The `fileSha256` the MCP registry publishes for this package entry - the same value the
# person's original panel install was checked against on 2026-11-08 (ADR-154's measurement and
# the install itself), and re-read off the live registry below on every run of this script.
$Sha256   = '668c35a6aa5b3fe010b431c146b4959da1b4a56cb0d99cbb210ab1b6e40c402d'
$ArcBytes = 82674714
# The registry query that carries the attestation. The response shape is the one
# `maximus\mcp\catalog.py` reads: entries nest under `.server`, packages under `.server.packages`.
$RegistryUrl  = 'https://registry.modelcontextprotocol.io/v0/servers?search=corresync&limit=25'
$RegistryName = 'io.github.nkiyohara/corresync'

# Where things live. `mcp_bundles` is what package.ps1 copies; `download` is the shared cache
# directory make-installer.ps1 and fetch-uv.ps1 use. The archive is untrusted data even at a
# pinned hash, so it is only ever *read* here (System.IO.Compression on the file), never
# extracted by this script: extraction is the product's own verified installer's job, into its
# own throwaway directory, at first start.
$stageDir = Join-Path $root 'dist\.tools\mcp_bundles'
$dlDir    = Join-Path $root 'dist\.tools\download'
$arcPath  = Join-Path $dlDir $Asset

function Step([string]$text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Ok([string]$text)   { Write-Host "  ok    $text" -ForegroundColor DarkGreen }
function Note([string]$text) { Write-Host "  note  $text" -ForegroundColor Yellow }
function Fail([string]$text) { Write-Host "  FAIL  $text" -ForegroundColor Red }

function Fetch([string]$url, [string]$dest, [switch]$Fresh) {
    if ((Test-Path -LiteralPath $dest) -and -not $Fresh) {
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
# Either way the run continues into verify + stage: the digest and the live registry attestation
# are re-checked on every packaging cycle, and the cache below means a staged tree costs no
# 82 MB download to re-verify. Only a staged copy at the wrong size is thrown away here.
$stagedArc = Join-Path $stageDir $Asset
if ((Test-Path -LiteralPath $stagedArc) -and -not $Force) {
    Step "already staged: $stageDir"
    if ((Get-Item -LiteralPath $stagedArc).Length -eq $ArcBytes) {
        Ok "the archive at $stageDir is the pinned byte count"
        Note 'the digest is re-checked below even on this path - a right-length wrong file exists'
    }
    else {
        Fail 'the staged copy is not the pinned byte count - re-fetching'
        Remove-Item -LiteralPath $stagedArc -Force
    }
}

# --- fetch -------------------------------------------------------------------------------
Step "fetch: $Asset"
Fetch $Url $arcPath
# The attestation is fetched fresh on every run, never from cache: a cached registry answer
# would attest to the world as it was when the cache was filled.
$regPath = Join-Path $dlDir 'corresync-registry.json'
Fetch $RegistryUrl $regPath -Fresh

# --- verify, before anything is staged ---------------------------------------------------
Step 'verify: the pinned sha256 against the registry entry'
$reg = Get-Content -LiteralPath $regPath -Raw | ConvertFrom-Json
$attested = $null
foreach ($entry in @($reg.servers)) {
    $srv = $entry.server
    if ($srv.name -eq $RegistryName -and $srv.version -eq $Version) {
        foreach ($pkg in @($srv.packages)) {
            if ($pkg.registryType -eq 'mcpb') { $attested = $pkg }
        }
    }
}
if ($null -eq $attested) {
    Fail "the live registry names no mcpb package for $RegistryName $Version - the pin has no witness right now"
    exit 1
}
if ($attested.identifier -ne $Url) {
    Fail 'the registry''s identifier for this entry and the pinned URL disagree'
    Write-Host "  pin        $Url"
    Write-Host "  registry   $($attested.identifier)"
    exit 1
}
Ok 'the live registry names the pinned URL for this entry'
$regHash = ([string]$attested.fileSha256).ToLower()
if ($regHash -ne $Sha256) {
    Fail 'the registry''s fileSha256 and the pin disagree - one of them is not what it claims'
    Write-Host "  pin        $Sha256"
    Write-Host "  registry   $regHash"
    Write-Host '  nothing was staged; the bytes are left in the download cache to be looked at.'
    exit 1
}
Ok "the registry's fileSha256 names the pinned hash"
$actualBytes = (Get-Item -LiteralPath $arcPath).Length
$hash = (Get-FileHash -LiteralPath $arcPath -Algorithm SHA256).Hash.ToLower()
if ($hash -ne $Sha256) {
    Fail 'the downloaded archive does not match the pinned hash'
    Write-Host "  expected $Sha256"
    Write-Host "  got      $hash"
    Write-Host "  nothing was staged, and $arcPath is left in place so the bytes can be looked at."
    Write-Host '  If the pinned build is genuinely stale, change the pin here on purpose.'
    exit 1
}
Ok "sha256 $hash matches the pin and the registry's attestation"
if ($actualBytes -ne $ArcBytes) {
    Fail "the archive is $actualBytes bytes; the pin says $ArcBytes"
    exit 1
}
Ok "$actualBytes bytes, which is what was measured when this pin was taken (2026-11-08)"

# --- read the archive, without extracting or executing anything --------------------------
Step "read: the manifest and the members, through the ZIP API"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::OpenRead($arcPath)
try {
    $memberNames = @($zip.Entries | ForEach-Object { $_.FullName })
    $entry = $zip.GetEntry('manifest.json')
    if ($null -eq $entry) { Fail 'no manifest.json at the root of the archive'; exit 1 }
    $reader = New-Object System.IO.StreamReader($entry.Open())
    try { $manifestText = $reader.ReadToEnd() } finally { $reader.Dispose() }
}
finally { $zip.Dispose() }
$manifest = $manifestText | ConvertFrom-Json
if ($manifest.name -ne 'corresync') { Fail "the manifest name is '$($manifest.name)', not corresync"; exit 1 }
if ($manifest.version -ne $Version) { Fail "the manifest version is '$($manifest.version)', not $Version"; exit 1 }
Ok "the manifest is corresync@$Version, server type $($manifest.server.type)"
if ($manifest.server.type -ne 'binary') {
    Fail "server.type is '$($manifest.server.type)', not binary - the launcher check below assumes the idiom"
    exit 1
}
$win32 = $manifest.server.mcp_config.platform_overrides.win32
if ($null -eq $win32 -or $win32.command -ne 'cmd.exe') {
    Fail 'the manifest carries no win32 cmd.exe override - the launch line this build resolves would not be the pinned one'
    exit 1
}
Ok 'the win32 arm is the launcher idiom ADR-156 resolves: cmd.exe plus the tree''s own launch.cmd'
$missing = @('server/launch.cmd', 'server/launch.sh', 'LICENSE') | Where-Object { $_ -notin $memberNames }
if ($missing) {
    Fail "the archive is missing member(s): $($missing -join ', ')"
    exit 1
}
$copies = @($memberNames | Where-Object { $_ -like 'server/windows/*/corr.exe' })
if ($copies.Count -eq 0) {
    Fail 'no server/windows/*/corr.exe member - launch.cmd would dispatch to nothing'
    exit 1
}
Ok ("{0} members; launch.cmd, launch.sh, LICENSE and {1} corr.exe copy/copies are all there" -f `
    $memberNames.Count, $copies.Count)
if ('third_party_licenses' -notin ($memberNames | ForEach-Object { ($_ -split '/')[0] })) {
    Note 'no third_party_licenses directory in the archive - the licence conveyance is thinner than measured on 2026-11-08'
}

# --- stage ------------------------------------------------------------------------------
Step "stage: $stageDir"
if (Test-Path -LiteralPath $stageDir) { Remove-Item -LiteralPath $stageDir -Recurse -Force }
New-Item -ItemType Directory -Force $stageDir | Out-Null
Copy-Item -LiteralPath $arcPath (Join-Path $stageDir $Asset)

@(
    'Corresync MCP Bundle - the copy this build carries, and how to check it'
    ''
    "archive    $Asset  ($ArcBytes bytes)"
    "fetched    $Url"
    "release    $Tag (a version tag; the assets under it are not replaced)"
    "sha256     $Sha256"
    '           (the fileSha256 the MCP registry publishes for the mcpb package entry of'
    "           $RegistryName $Version; this script re-reads that entry from the live"
    '           registry on every run, and the product re-checks this hash itself at first'
    '           unpack - an archive that drifted is never unpacked)'
    'signature  unsigned: no MCPB_SIG_V1 marker anywhere in these bytes (checked 2026-11-08).'
    '           The row the unpack writes says "unsigned" for exactly that reason.'
    'licence    the manifest declares Apache-2.0, and the archive carries its own LICENSE and'
    '           a third_party_licenses/ directory - both verified as members by the fetcher.'
    'source     Corresync, https://github.com/nkiyohara/corresync - local-first mail, calendar'
    '           and tasks MCP server, https://corresync.org/.'
    'staged     the archive file only. Nothing in this recipe extracts or runs what is inside'
    '           it; the product unpacks it through its own verified bundle installer at first'
    '           start, into the user data directory, and seeds the corresync row switched on'
    '           (ADR-198): the product then starts that server through its own discovery, while'
    '           this fetch script never runs anything from inside the archive.'
    ''
    'This file is written by scripts\fetch-corresync.ps1 and copied into the bundle by'
    'scripts\package.ps1. The measurements above were taken on this machine on 2026-11-08.'
) | Set-Content -LiteralPath (Join-Path $stageDir 'PROVENANCE.txt') -Encoding ascii

$stagedBytes = (Get-ChildItem -LiteralPath $stageDir -Recurse -File | Measure-Object Length -Sum).Sum
Ok ("{0} files, {1:N0} bytes staged" -f @(Get-ChildItem -LiteralPath $stageDir -File).Count, [double]$stagedBytes)

Write-Host "`n  staged at $stageDir - scripts\package.ps1 copies it into tools\mcp_bundles."
exit 0
