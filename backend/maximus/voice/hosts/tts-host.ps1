#Requires -Version 5.1
<#
.SYNOPSIS
    Speaks text through the Windows speech synthesiser that is already installed.

.DESCRIPTION
    A long-lived host rather than one process per sentence: process startup is a few hundred
    milliseconds, and a voice assistant that hesitates before every sentence is not a voice
    assistant. The Python side (voice/tts.py) writes one JSON command per line and reads one
    JSON event per line back.

    Interruption is done by *killing this process*, not by a command: Speak() is synchronous,
    so a "stop" line written to stdin would not be read until the sentence had already been
    spoken. SAPI stops producing sound the moment its process is gone, which is the behaviour
    barge-in needs. That is a deliberate trade — a stop command that cannot be heard is worse
    than a documented kill.

    Nothing is installed or downloaded. Voices are whatever SAPI has registered, and the host
    reports them at startup so the caller never has to guess a voice name.

.CONTRACT
    startup  {"cmd":"ready","voices":["Microsoft Hortense Desktop",…],
              "locales":{"Microsoft Hortense Desktop":"fr-FR",…},"default":"…"}
    in       {"cmd":"speak","text":"…","voice":"…"?}   {"cmd":"params","rate":-2?,"volume":80?}
             {"cmd":"voices"}   {"cmd":"quit"}
    out      {"cmd":"begin","chars":N}  …  {"cmd":"end","ms":N,"voice":"…"}
             {"cmd":"voices",…}  {"cmd":"params","rate":N,"volume":N}
    errors   {"cmd":"error","code":"…","detail":"…"}
#>
[CmdletBinding()]
param(
    [string]$Voice = '',
    [ValidateRange(-10, 10)][int]$Rate = 0,
    [ValidateRange(0, 100)][int]$Volume = 100,
    # Renders to a file instead of to the speakers. This is what makes the voice path
    # measurable without a microphone: synthesise a known sentence, feed the WAV to the
    # recogniser, and compare the words.
    [string]$WaveFile = '',
    [switch]$ProbeOnly
)

$ErrorActionPreference = 'Stop'
# Pinned, not inherited: every event below is JSON and may carry the text being spoken.
# Measured, the console hands out UTF-8 on this runtime either way, but a voice host that
# emits "?" for an accented sentence is a bug nobody would see in an English log.
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Write-Json($object) {
    ConvertTo-Json -InputObject $object -Compress
    [Console]::Out.Flush()
}

try {
    Add-Type -AssemblyName System.Speech
}
catch {
    Write-Json @{ cmd = 'error'; code = 'assembly_unavailable'; detail = $_.Exception.Message }
    exit 2
}

$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$synth.Rate = $Rate
$synth.Volume = $Volume

$installed = @($synth.GetInstalledVoices() | Where-Object { $_.Enabled })
$voices = @($installed | ForEach-Object { $_.VoiceInfo.Name })
# The locale beside every name. A language picker cannot be built from voice names: "Microsoft
# Hortense Desktop" tells a user nothing about French and tells the code nothing about which
# voice to pick for a language. Culture.Name is what SAPI itself records, so it is asked for
# rather than guessed from the name — the same rule the voice names follow.
$locales = [ordered]@{}
foreach ($v in $installed) { $locales[$v.VoiceInfo.Name] = $v.VoiceInfo.Culture.Name }
if ($voices.Count -eq 0) {
    Write-Json @{ cmd = 'error'; code = 'no_voice' }
    exit 2
}

$chosen = if ($Voice) { $Voice } else { $synth.Voice.Name }
if ($Voice -and ($voices -notcontains $Voice)) {
    Write-Json @{ cmd = 'error'; code = 'unknown_voice'; detail = $Voice; voices = $voices }
    exit 2
}
if ($Voice) { $synth.SelectVoice($Voice) }

if ($ProbeOnly) {
    Write-Json @{ ok = $true; probe = $true; voices = $voices; locales = $locales; default = $synth.Voice.Name }
    exit 0
}

Write-Json @{ cmd = 'ready'; voices = $voices; locales = $locales; default = $synth.Voice.Name }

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
        'quit' { break while }

        'speak' {
            if (-not $command.text) {
                Write-Json @{ cmd = 'error'; code = 'empty_text' }
                continue
            }
            if ($command.voice -and ($voices -contains $command.voice) -and $command.voice -ne $synth.Voice.Name) {
                $synth.SelectVoice($command.voice)
            }
            if ($WaveFile) {
                # SetOutputToWaveFile (SetWaveFile is the obsolete spelling and is not on the
                # type at all on this runtime — measured, not assumed).
                $synth.SetOutputToWaveFile($WaveFile)
            }
            $started = [System.Diagnostics.Stopwatch]::StartNew()
            Write-Json @{ cmd = 'begin'; chars = $command.text.Length; voice = $synth.Voice.Name }
            $synth.Speak([string]$command.text)
            $started.Stop()
            Write-Json @{ cmd = 'end'; ms = [int]$started.Elapsed.TotalMilliseconds; voice = $synth.Voice.Name }
            if ($WaveFile) {
                # Pointing the output back at the default device is what closes and flushes
                # the WAV writer; leaving it attached means the file has no valid header
                # length until the process exits, and a reader that trusts the header reads a
                # truncated file.
                $synth.SetOutputToDefaultAudioDevice()
            }
        }

        'params' {
            # Rate and volume change here rather than by restarting the host, so a settings
            # change lands on the next sentence instead of needing an app restart. SAPI
            # validates the range itself, and a value it rejects is an error event on the
            # contract — not an exception that takes the long-lived host down with it.
            try {
                if ($null -ne $command.rate)   { $synth.Rate   = [int]$command.rate }
                if ($null -ne $command.volume) { $synth.Volume = [int]$command.volume }
                Write-Json @{ cmd = 'params'; rate = $synth.Rate; volume = $synth.Volume }
            }
            catch {
                Write-Json @{ cmd = 'error'; code = 'bad_params'; detail = $_.Exception.Message }
            }
        }

        'voices' { Write-Json @{ cmd = 'voices'; voices = $voices; locales = $locales; default = $synth.Voice.Name } }

        default { Write-Json @{ cmd = 'error'; code = 'unknown_command'; detail = $command.cmd } }
    }
}

$synth.Dispose()
