#Requires -Version 5.1
<#
.SYNOPSIS
    Plays WAV files handed to it one line at a time, through the default audio device.

.DESCRIPTION
    The playback half of the Piper engine (voice/piper.py). Piper answers with raw PCM per
    sentence; the Python side wraps each sentence in a WAV and hands this host the path.

    Long-lived, unlike tts-play-host.ps1, and the reason is a measurement rather than a taste.
    Measured 2026-10-29 on this machine: one invocation of tts-play-host.ps1 against a 0.20 s
    WAV took **749 ms, 768 ms, 1097 ms** — so the shell start alone sits between the assistant
    and its first sound, once per sentence. A voice assistant that hesitates two-thirds of a
    second before every sentence is not a voice assistant. Here the start is paid once per
    answer, and each sentence costs only the time the sound itself takes.

    Interruption is still done by *killing this process*, for the reason tts-host.ps1 and
    tts-play-host.ps1 both give: PlaySync() is synchronous, so a "stop" line written to stdin
    would not be read until the file had already been played. The sound stops the moment the
    process is gone. What the queue adds on top is a second, cheaper stop: the Python side can
    simply stop sending files, and the host goes quiet between sentences without being killed.
    Both are used — kill mid-sentence, stop-sending between them.

    Nothing is installed or downloaded: System.Media.SoundPlayer is part of the .NET Framework
    every Windows install carries. It plays uncompressed PCM WAV, which is exactly what the
    Python side writes — and it does *not* notice a file that is not a WAV. Measured 2026-10-29:
    pointed at a .ps1 file, Load() accepted it, PlaySync() returned immediately, and the host
    reported the sentence as played. The header check below is what turns that into an error.

.CONTRACT
    startup  {"cmd":"ready"}
    in       {"cmd":"play","file":"C:\\…\\sentence.wav"}   {"cmd":"quit"}
    out      {"cmd":"begin","file":"…"}  …  {"cmd":"end","file":"…","ms":N}
             {"cmd":"quit"}
    errors   {"cmd":"error","code":"bad_command"|"no_file"|"not_a_wav"|"play_failed"|
              "unknown_command"|"player_unavailable","detail":"…"}
             — and the host stays alive: one sentence that cannot be played costs one sentence
    exit     0 after quit or stdin close; 2 if the .NET type is unavailable
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
# Pinned, not inherited: every line below is JSON and may carry a path with non-ASCII in it. The
# output half is what the Python side reads back; the input half is how the path arrives. Both are
# pinned because neither is a given — the default is whatever codepage this machine was installed
# with, and a sentence written to a path in a script the codepage cannot represent is a sentence
# that silently never plays.
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
try { [Console]::InputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Write-Json($object) {
    ConvertTo-Json -InputObject $object -Compress
    [Console]::Out.Flush()
}

function Test-WavHeader([string]$Path) {
    <#
    .SYNOPSIS
        True if the file opens as a RIFF/WAVE container.
    .DESCRIPTION
        Twelve bytes read, not the file. SoundPlayer's own loader does not reject a file that is
        not a WAV — it accepts it, plays nothing, and returns — so this is the only place the two
        halves can tell "silence" from "not audio at all". The check is on the container, not on
        the encoding inside it: PCM is what the Python side writes, and a WAV holding a codec
        SoundPlayer cannot decode still throws inside PlaySync, which the caller catches.
    #>
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            $header = New-Object byte[] 12
            $read = $stream.Read($header, 0, 12)
        }
        finally {
            $stream.Dispose()
        }
    }
    catch {
        return $false
    }
    if ($read -lt 12) { return $false }
    # "RIFF" at 0 and "WAVE" at 8, by byte value rather than by string, so no encoding is involved.
    return ($header[0] -eq 0x52 -and $header[1] -eq 0x49 -and $header[2] -eq 0x46 -and
        $header[3] -eq 0x46 -and $header[8] -eq 0x57 -and $header[9] -eq 0x41 -and
        $header[10] -eq 0x56 -and $header[11] -eq 0x45)
}

try {
    $player = New-Object System.Media.SoundPlayer
}
catch {
    Write-Json @{ cmd = 'error'; code = 'player_unavailable'; detail = $_.Exception.Message }
    exit 2
}

Write-Json @{ cmd = 'ready' }

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    if (-not $line.Trim()) { continue }

    try {
        $command = $line | ConvertFrom-Json
    }
    catch {
        Write-Json @{ cmd = 'error'; code = 'bad_command'; detail = $_.Exception.Message }
        continue
    }

    switch ($command.cmd) {
        'quit' {
            Write-Json @{ cmd = 'quit' }
            break while
        }

        'play' {
            if (-not $command.file) {
                Write-Json @{ cmd = 'error'; code = 'no_file' }
                continue
            }
            if (-not (Test-Path -LiteralPath $command.file -PathType Leaf)) {
                # The Python side deletes each WAV as soon as this line comes back, so a
                # missing file is either a path that was never written or one removed early.
                Write-Json @{ cmd = 'error'; code = 'no_file'; detail = [string]$command.file }
                continue
            }
            # The header is checked before anything is handed to SoundPlayer, because of what
            # was measured rather than of what was expected: pointed at a .ps1 file, Load() did
            # not throw, PlaySync() returned at once, and the host reported the sentence as
            # played. A file that is not a WAV is a bug on the Python side or a truncated
            # write, and either way it has to come back as an error rather than as silence with
            # an `end` line after it.
            if (-not (Test-WavHeader -Path $command.file)) {
                Write-Json @{
                    cmd = 'error'; code = 'not_a_wav'
                    detail = 'the file does not start with RIFF....WAVE'
                    file = [string]$command.file
                }
                continue
            }
            try {
                # Load before PlaySync: SoundPlayer reads the whole file into memory here, so
                # the handle on it is released before the sound starts and the Python side can
                # delete the file the moment the `end` line arrives.
                $player.SoundLocation = [string]$command.file
                $player.Load()
                $started = [System.Diagnostics.Stopwatch]::StartNew()
                Write-Json @{ cmd = 'begin'; file = [string]$command.file }
                # PlaySync, not Play: the host must sit inside the sound, so that the `end` line
                # means "this sentence is over" — which is what the Python side waits on, and what
                # it stops sending files after.
                #
                # Inside the same try as Load, and that is not laziness. Measured: pointed at a
                # file it did not like, PlaySync threw, $ErrorActionPreference = 'Stop' ended the
                # script, and the Python side's next read got a closed stdout. One sentence that
                # cannot be played must cost one sentence, not the whole answer.
                $player.PlaySync()
                $started.Stop()
                Write-Json @{
                    cmd = 'end'; file = [string]$command.file
                    ms = [int]$started.Elapsed.TotalMilliseconds
                }
            }
            catch {
                Write-Json @{
                    cmd    = 'error'; code = 'play_failed'
                    detail = $_.Exception.Message; file = [string]$command.file
                }
            }
        }

        default {
            Write-Json @{ cmd = 'error'; code = 'unknown_command'; detail = [string]$command.cmd }
        }
    }
}

$player.Dispose()
