#Requires -Version 5.1
<#
.SYNOPSIS
    Plays one WAV file through the default audio device, then exits.

.DESCRIPTION
    The playback half of the HTTP speech engine (voice/tts_http.py): the synthesis happens on
    another machine, and this host is the only thing between the WAV it sent and the speakers
    on this one. Nothing is installed or downloaded — System.Media.SoundPlayer is part of the
    .NET Framework every Windows install carries.

    Short-lived on purpose, unlike tts-host.ps1: there is no session to keep open, so the
    PowerShell start is paid once per answer rather than once per sentence, and the process
    living exactly as long as the sound is what lets the Python side wait on it.

    Interruption is done by *killing this process*, for the reason tts-host.ps1 documents for
    Speak(): PlaySync() is synchronous, so a "stop" line written to stdin would not be read
    until the file had already been played. The sound stops the moment the process is gone.

.CONTRACT
    in       the WAV path as the first positional argument
    out      {"ok":true,"ms":N}; exit 0
    errors   {"ok":false,"code":"…","detail":"…"}; exit 2
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)][string]$WaveFile
)

$ErrorActionPreference = 'Stop'
# Pinned, not inherited: the one line below is JSON, and a host that mangles its own contract
# line turns a played sentence into an unparseable one.
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Write-Json($object) {
    ConvertTo-Json -InputObject $object -Compress
    [Console]::Out.Flush()
}

if (-not (Test-Path -LiteralPath $WaveFile -PathType Leaf)) {
    # The Python side deletes the file when this process exits, so a missing file is either a
    # path that was never written or one that was removed early — both are named, neither is
    # silence.
    Write-Json @{ ok = $false; code = 'no_file'; detail = $WaveFile }
    exit 2
}

try {
    $player = New-Object System.Media.SoundPlayer
    $player.SoundLocation = $WaveFile
    $started = [System.Diagnostics.Stopwatch]::StartNew()
    # PlaySync, not Play: the process has to stay alive for exactly as long as the sound does,
    # so that "the process is gone" means "the sentence is over" — which is what the Python
    # side waits on, and what it kills when asked to stop.
    $player.PlaySync()
    $started.Stop()
    Write-Json @{ ok = $true; ms = [int]$started.Elapsed.TotalMilliseconds }
    exit 0
}
catch {
    # A WAV SoundPlayer cannot load — anything but uncompressed PCM — lands here. The caller
    # reports a failed sentence rather than playing silence and calling it a success.
    Write-Json @{ ok = $false; code = 'play_failed'; detail = $_.Exception.Message }
    exit 2
}
