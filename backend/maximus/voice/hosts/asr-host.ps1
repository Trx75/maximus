#Requires -Version 5.1
<#
.SYNOPSIS
    One utterance in, one answer out: recognises a WAV on stdin using the Windows
    desktop speech recognizer that is already installed on the machine.

.DESCRIPTION
    Maximus does the capture and the speech detection; this host only answers the question
    "what was said in these bytes". Keeping it separate is what makes the voice path test
    without a microphone and honest about what it can hear: the recognizer is whatever SAPI
    has registered, and this script reports its language rather than assuming one.

    Nothing is installed or downloaded. If no recognizer is registered, the script says so
    on stdout as JSON and exits non-zero — a voice pipeline that silently "recognised"
    nothing would be reporting a success that never happened.

.INPUT/OUTPUT CONTRACT (the Python side depends on it; see voice/asr.py)
    stdin : one RIFF/WAVE file, PCM, mono, any sample rate the WAV header declares.
    stdout: exactly one JSON line:
            {"ok":true,"text":"…","confidence":0.58,"language":"fr-FR","latency_ms":412}
            {"ok":false,"code":"no_match","language":"fr-FR"}      heard, understood nothing
            {"ok":false,"code":"no_recognizer"}                    nothing registered
    -ProbeOnly: {"ok":true,"probe":true,"language":"fr-FR","id":"MS-1036-80-DESK",
            "installed":[…],"cultures":{"MS-1036-80-DESK":"fr-FR"},
            "requested_language":"fr","matched":true}
            "matched" is false when -Language named a language no installed recognizer speaks;
            the answer then still names the recognizer that was used anyway.
    stderr: diagnostics only. Never parsed.

    Text is UTF-8. Measured: ConvertTo-Json does not escape non-ASCII on this runtime and
    the console encodes to UTF-8 whether or not anything set it, so "Très bien" comes back
    as bytes C3 A8. The line below pins that instead of inheriting it, because a French
    recogniser whose output is a question mark is worse than one that is missing.
#>
[CmdletBinding()]
param(
    # How many phrases one run may walk before the answer is declared cut short. Bounds the
    # walk below; it is not a limit on how long a segment may be.
    [ValidateRange(1, 200)][int]$MaxPhrases = 20,
    # Wall-clock cap on the walk. It has to be shorter than the timeout the Python client
    # puts on this process, so that a recogniser which stops answering answers *here* — with
    # the phrases it managed — instead of being killed and reported as a broken host. The
    # client no longer trusts this default: voice/asr.py passes its own configured timeout
    # minus five seconds (``asr_timeout_s`` is 2 to 120 s, and a fixed 15 here would outlast
    # a 2-second ask and get the process killed instead). The default is what the client's
    # own 20 s default produces, kept for anyone who runs this host by hand.
    [ValidateRange(1, 120)][int]$TimeoutSec = 15,
    # The conversation language, e.g. "fr" or "fr-FR". A Windows desktop recogniser is one
    # language, so this is how the language someone configured reaches the machine: the host
    # picks the installed recogniser that speaks it instead of taking whatever SAPI happens to
    # have registered first. Empty means "no preference", which is the old behaviour.
    [string]$Language = '',
    [switch]$ProbeOnly
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Write-Json($object) {
    ConvertTo-Json -InputObject $object -Compress
}

try {
    Add-Type -AssemblyName System.Speech
}
catch {
    Write-Json @{ ok = $false; code = 'assembly_unavailable'; detail = $_.Exception.Message }
    exit 2
}

$installed = @([System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers())
if ($installed.Count -eq 0) {
    Write-Json @{ ok = $false; code = 'no_recognizer' }
    exit 2
}

# Which installed recognizer answers is a decision, and until 2026-10-19 this file made it by
# taking InstalledRecognizers()[0] and building the engine with the parameterless constructor —
# which follows the operating system's own default, not the language the product was configured
# with. On the development machine that is invisible, because exactly one desktop recognizer is
# registered there (MS-1036-80-DESK, fr-FR). On a machine with two it is not: [voice].language
# would say "fr" in the panel while the recognizer actually transcribing was whichever one
# Windows preferred, and a French sentence handed to an en-US recognizer comes back as noise.
# So the culture is decoded for every installed recognizer, and the one that speaks the
# requested language is the one constructed. When none does, the default is still used — a
# recognizer that hears another language is worth having, and refusing speech because of a
# language pin would be worse — but the answer says so, in a field the caller reports.
#
# RecognitionCulture came back with an empty Name on this runtime (measured, on both
# PowerShell 5.1 and 7), while the token carries the locale: MS-<lcid>-… and 1036 = 0x040C
# = fr-FR. So read the culture if it answers, otherwise decode the token, and say "unknown"
# rather than assuming English.
function Get-RecognizerCulture($info) {
    if ($info.RecognitionCulture -and $info.RecognitionCulture.Name) {
        return $info.RecognitionCulture.Name
    }
    if ($info.Id -match 'MS-(\d{4})-') {
        try { return (New-Object System.Globalization.CultureInfo([int]$Matches[1])).Name } catch { return '' }
    }
    return ''
}

$cultures = [ordered]@{}
foreach ($info in $installed) { $cultures[$info.Id] = Get-RecognizerCulture $info }

$chosen = $installed[0]
$requested = $Language.Trim()
$matched = $true
if ($requested) {
    $wanted = $requested.ToLowerInvariant()
    $matched = $false
    foreach ($info in $installed) {
        $code = ([string]$cultures[$info.Id]).ToLowerInvariant()
        if (-not $code) { continue }
        # "fr" honours fr-FR and a hypothetical fr-CA; "fr-FR" also honours a recognizer that
        # only reports a bare "fr", because a desktop recognizer is one region at a time.
        if ($code -eq $wanted -or $code.Split('-')[0] -eq $wanted -or $wanted.Split('-')[0] -eq $code) {
            $chosen = $info
            $matched = $true
            break
        }
    }
    if (-not $matched) { $chosen = $installed[0] }
}

$language = [string]$cultures[$chosen.Id]
if (-not $language) { $language = 'unknown' }

if ($ProbeOnly) {
    Write-Json @{
        ok                 = $true
        probe              = $true
        language           = $language
        id                 = $chosen.Id
        installed          = @($installed | ForEach-Object { $_.Id })
        cultures           = $cultures
        requested_language = $requested
        matched            = $matched
    }
    exit 0
}

$stdin = [Console]::OpenStandardInput()
$buffer = New-Object System.IO.MemoryStream
$stdin.CopyTo($buffer)
$bytes = $buffer.ToArray()

if ($bytes.Length -lt 44) {
    Write-Json @{ ok = $false; code = 'empty_audio'; language = $language; bytes = $bytes.Length }
    exit 2
}

# Recognize() — the synchronous call — cannot walk a segment, and this is measured, not
# inferred: on a 63 896 byte WAV it returned "Au sont les toilettes" and left the stream
# position at 63 896, i.e. it had already read the whole file; the second call then threw
# "Aucune entrée audio n'a été fournie à ce module de reconnaissance". So a loop over
# Recognize() does not walk the audio after a pause, it dies on the second turn — which is
# exactly how this host used to fail, on every input, with no JSON on stdout at all.
#
# RecognizeAsync with RecognizeMode.Multiple does walk it, also measured: a 145 948 byte WAV
# holding two synthesised sentences produced two SpeechRecognized results
# ("Au sont les toilettes" 0.547, "voilà ça va très bien" 0.61), RecognizeCompleted with
# InputStreamEnded=True, and the stream position at the end of the file.
#
# The event names are the ones this runtime exposes (measured by reflection on 5.1):
# SpeechRecognized, SpeechRecognitionRejected, RecognizeCompleted. There is no
# SpeechRecognitionError and no SpeakEnd on this type, so a failure shows up as
# RecognizeCompleted carrying an Error, which is checked below rather than assumed absent.
# Constructed from the RecognizerInfo the selection above chose, not from the parameterless
# constructor: the latter ignores the choice and takes the operating system's default, which is
# exactly the mismatch this block exists to remove. Measured on this machine with the only
# recognizer it has, both forms answer the same fr-FR audio identically.
$engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine(,$chosen)
$engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))

$buffer.Position = 0
$engine.SetInputToWaveStream($buffer)

# The event actions run in another runspace, so they are handed the lists they fill through
# -MessageData rather than closing over them.
$phrases = New-Object System.Collections.Generic.List[object]
$finished = New-Object System.Collections.Generic.List[object]

$subscriptions = @()
$subscriptions += Register-ObjectEvent -InputObject $engine -EventName SpeechRecognized `
    -MessageData $phrases -Action {
        $r = $Event.SourceEventArgs.Result
        $null = $Event.MessageData.Add(@{ text = $r.Text; confidence = $r.Confidence })
    }
$subscriptions += Register-ObjectEvent -InputObject $engine -EventName SpeechRecognitionRejected `
    -MessageData $finished -Action {
        $null = $Event.MessageData.Add('rejected')
    }
$subscriptions += Register-ObjectEvent -InputObject $engine -EventName RecognizeCompleted `
    -MessageData $finished -Action {
        $e = $Event.SourceEventArgs
        $null = $Event.MessageData.Add($(if ($e.Error) { "error: $($e.Error)" } else { 'completed' }))
    }

$started = [System.Diagnostics.Stopwatch]::StartNew()
$engine.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)

# Polling rather than Wait-Event: measured, Wait-Event on 5.1 binds -SourceIdentifier and
# nothing friendlier, and a poll loop is where the two bounds live — the phrase cap and the
# wall clock. Start-Sleep is what lets the queued events run; the phrases arrive during it.
$truncated = $false
$deadline = [DateTime]::Now.AddSeconds($TimeoutSec)
while ($true) {
    if ($phrases.Count -ge $MaxPhrases) {
        # A stream that kept producing phrases would otherwise hold this process (and the
        # voice segment behind it) open, so the walk is bounded and says it was cut short.
        $truncated = $true
        break
    }
    if ($finished.Count -gt 0) { break }
    if ([DateTime]::Now -ge $deadline) {
        $truncated = $true
        break
    }
    Start-Sleep -Milliseconds 50
}
if ($phrases.Count -lt $MaxPhrases -and $finished.Count -eq 0) {
    # Nothing told us the stream ended: stop the walk so the engine does not outlive the run.
    $engine.RecognizeAsyncStop()
}
$engine.Dispose()
Get-EventSubscriber | Unregister-Event
$started.Stop()
$hostFailure = @($finished | Where-Object { $_ -like 'error:*' })

if ($phrases.Count -eq 0) {
    # "No recognisable speech in these samples" is a real answer and must not be dressed up
    # as an empty success. It is also not the same answer as "the recogniser never finished",
    # so the two are reported apart.
    $code = if ($hostFailure.Count -gt 0) { 'recogniser_failed' } elseif ($truncated) { 'recognise_incomplete' } else { 'no_match' }
    Write-Json @{
        ok         = $false
        code       = $code
        language   = $language
        detail     = $(if ($hostFailure.Count -gt 0) { $hostFailure[0] } else { $null })
        latency_ms = [int]$started.Elapsed.TotalMilliseconds
    }
    # Hearing nothing is not an error; not finishing is. The distinction reaches voice/asr.py
    # through the JSON above — `ok` false with a `code` — not through this exit code: run_host
    # reads the payload and ignores the return code, which is kept only for a person running
    # this host by hand. (Measured 2026-10-26: asr.py's only use of `returncode` is the
    # "exit N" detail on a payload that failed to parse at all.)
    exit $(if ($code -eq 'no_match') { 0 } else { 1 })
}

# One answer per call is the contract, so the phrases are joined and the confidence is the
# mean — an average of what was actually heard, not the best phrase's number. Summed by
# hand: Measure-Object -Property cannot read the keys of a hashtable (measured — it reports
# the property as missing and returns nothing).
$text = ($phrases | ForEach-Object { $_.text }) -join ' '
$total = 0.0
foreach ($phrase in $phrases) { $total += $phrase.confidence }
$confidence = [math]::Round($total / $phrases.Count, 4)

Write-Json @{
    ok         = $true
    text       = $text
    confidence = $confidence
    language   = $language
    phrases    = $phrases.Count
    truncated  = $truncated
    latency_ms = [int]$started.Elapsed.TotalMilliseconds
}
