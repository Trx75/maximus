"""One sentence per setting: what it is for, and what changing it costs.

This table exists because the same question gets asked in two places — the info bubble on a
settings row, and the settings reference in the help site — and two answers to one question is
how a manual starts lying. ``settings.describe`` puts this text on the wire as
``SettingDescription.help``, the panel draws it as the bubble, and
``scripts/help-site.py`` renders the settings page of the help site from the same rows. A path
with no entry here gets no bubble and prints its path on the help page, which is the visible
signal that the entry is missing.

What this table deliberately does **not** carry:

* *why a change waits for a restart* — that sentence is ``RESTART_FIELDS``/``REFUSED_FIELDS``,
  because it is a fact about the process, not a description of the value;
* *why a value is unusable right now* — that is ``warning_for``, which knows what this machine
  has;
* *the bounds* — pydantic owns those, and the help page prints them from the schema rather than
  restating a number that can drift.

Keep each entry to what a person needs before they touch the box: what it changes, and what
changing it costs.
"""

from __future__ import annotations

HELP: dict[str, str] = {
    # ------------------------------------------------------------------ the engine
    "llm.engine": (
        "Which server answers. Strata is the local server this product was built against; "
        "Anthropic and OpenAI are cloud APIs, so choosing one sends your conversation to that "
        "company. Ollama and custom run on an address you name. The change lands on the next "
        "turn — an answer being written now keeps the engine it started on."
    ),
    "llm.base_url": (
        "Where that engine is asked. Empty means the address the engine uses by default; a "
        "custom endpoint has no default and is refused until you type one, because an address "
        "nobody typed is not an address to send a prompt to."
    ),
    "llm.api_key": (
        "The credential for a cloud engine. It is stored in settings.json under the data dir in "
        "plain text — that file is the only place this build can remember a value across "
        "launches — and it is never sent back to this page or written to a log line."
    ),
    "llm.model": (
        "Which model the engine is asked for. Empty means ask the server for its own list and "
        "use what it reports, which is what a local server with one model loaded expects."
    ),
    "llm.timeout_s": (
        "How long one answer may take to arrive before the turn gives up. Raise it for a slow "
        "local model that is thinking; leave it low if you would rather see an error than wait."
    ),
    "llm.connect_timeout_s": (
        "How long to wait for the server to accept the connection at all. It answers the "
        "'is anything running there' question separately from 'is it thinking', so a server that "
        "is down fails in seconds rather than after the answer timeout."
    ),
    "llm.max_retries": (
        "How many times a failed request is retried before the turn reports the failure. Each "
        "retry costs the full timeout again, so this is the difference between a hiccup and a "
        "long wait."
    ),
    "llm.max_tokens": (
        "How much the model may write in one answer, counting its private reasoning as well as "
        "the text you see. Too small and a thinking model spends the whole budget on reasoning "
        "and returns nothing — that failure is reported as cut off, not as an empty answer."
    ),
    "llm.temperature": (
        "How varied the answers are. Lower is steadier and more literal, higher is more "
        "exploratory. It changes wording, not what the assistant is allowed to do."
    ),
    "llm.top_p": (
        "A second sampling control, for people who prefer it to temperature. Empty means the "
        "server decides, and the server's own default is then what you get."
    ),
    "llm.reasoning_effort": (
        "How much private thinking the engine is asked for. Not every engine has the lever: "
        "Anthropic is given a budget instead, Ollama only a yes or no, and auto leaves the "
        "choice to the server. Asking for more does not show you more — the notes appear only "
        "when you press Show thinking, they are never stored, and they are never part of the "
        "answer."
    ),
    # ------------------------------------------------------------------ the socket
    "server.health_interval_s": (
        "How often the assistant publishes its own health frame — the one the status bar and the "
        "probes read. Shorter is more responsive and slightly noisier on the wire."
    ),
    "server.parent_watch_s": (
        "How often the backend checks that the window which started it still exists. This is what "
        "stops an orphaned backend holding a port and a live token after the window is closed, so "
        "a large value means a dead session lingers longer."
    ),
    "server.perf_interval_s": (
        "How often the engine's instrument panel is read for the graphs. The engine samples its "
        "own hardware about once a second, so asking faster than that learns nothing and only "
        "costs a request."
    ),
    "server.ws_replay_size": (
        "How many recent events a window that connects gets, so a window that reloads mid-answer "
        "catches up instead of showing a blank conversation. It is a buffer allocated at startup."
    ),
    "server.bind_host": (
        "Which network address the backend listens on. It stays on this machine by default, and "
        "widening it is a deliberate act in config.toml with an environment opt-in — never "
        "something a page can ask for."
    ),
    "server.port": (
        "The port the backend listens on. The window starts this process and picks the port "
        "itself, so a port set here would be ignored rather than honoured."
    ),
    "server.allowed_origins": (
        "Which pages may open a socket to this process. It names exact origins — wildcards are "
        "refused — and it is fixed in config.toml before the socket is bound, because a setting "
        "that decides who may talk to the assistant cannot be changed by whoever is talking to "
        "it."
    ),
    # ------------------------------------------------------------------ where things live
    "paths.data_dir": (
        "The folder holding the conversation store, the settings file, the logs, the skills and "
        "the downloaded models. It cannot be set from the panel because the settings file that "
        "would hold that choice lives inside the folder it names — set it in config.toml or with "
        "MAXIMUS_DATA_DIR before the app starts."
    ),
    "logging.level": (
        "How much the assistant writes about itself. DEBUG shows every request, tool call and "
        "voice frame — useful when something is wrong, noisy the rest of the time. It applies to "
        "the next line written, not to lines already in the file."
    ),
    "logging.file": (
        "Which file the log goes to. Empty means under the data dir. A packaged build's console "
        "output may go nowhere at all, so this file is the only post-mortem there is."
    ),
    "logging.max_bytes": (
        "How big the log file grows before it is rotated. The bound exists so a debugging session "
        "cannot fill the disk; the rotation keeps the newest lines."
    ),
    "logging.backup_count": (
        "How many rotated log files are kept beside the current one. Zero means only the live "
        "file survives a rotation."
    ),
    "logging.console": (
        "Whether the log is also written to the console the window shows. It is what makes a "
        "development run legible; the file is what survives it."
    ),
    # ------------------------------------------------------------------ speech out
    # 400 characters is the ceiling this table enforces (``test_settings`` counts it), because the
    # bubble is read at a glance over a sentence being spoken. The two facts that must survive the
    # trim are that piper is the default and that a missing voice is a reported problem rather than
    # a silent switch to ``system`` — the second is the one a person can act on.
    "voice.tts_engine": (
        "What turns the answer into sound. piper is the default: a local neural voice on your CPU, "
        "needing no network once its voices are fetched once by hand. system is this machine's own "
        "synthesiser; openai is any server speaking that one HTTP shape. A piper voice that is "
        "missing is reported, never swapped for system. There is no Anthropic entry: it serves no "
        "audio."
    ),
    "voice.tts_base_url": (
        "Where speech output is asked for. Empty means the address that engine uses by default; "
        "a local server needs one."
    ),
    "voice.tts_api_key": (
        "The credential for a speech server that asks for one. Never shown back to this page and "
        "never written to a log line; the state beside the box is all this page is told."
    ),
    "voice.tts_model": (
        "Which speech model the server is asked for. There is no default to fall back on, so an "
        "HTTP engine needs a name — a model the server does not serve is a failure you find out "
        "about by hearing nothing."
    ),
    "voice.tts_voice": (
        "Which voice reads the answer. The names belong to the engine, not to this app: a Windows "
        "voice is 'Microsoft Hortense Desktop', a Piper voice is 'fr_FR-siwis-medium', an OpenAI "
        "voice is 'alloy'. Empty means the engine picks — for Piper that is the installed voice "
        "whose own language matches the conversation language. A name an engine does not know says "
        "so out loud instead of quietly switching."
    ),
    "voice.tts_rate": (
        "How fast the voice speaks, in steps from -10 to 10. It is a percentage shift, not a "
        "seconds setting, and the engine you picked applies it — the same number means the same "
        "pace under either one."
    ),
    "voice.tts_volume": (
        "How loud the voice is, 0 to 100. It is separate from your Windows volume, so a whisper "
        "here is not your speaker being turned down."
    ),
    "voice.auto_speak": (
        "Whether every answer is read aloud. Off means the answer is written and stays silent — "
        "the conversation still runs, and you can still hear one answer by asking for it."
    ),
    "voice.french_speech": (
        "Whether a French conversation's digits are read as prose: `16h30` spoken *seize heures "
        "trente*, a date spoken as its date, a price as a price. It only runs while the language "
        "is French, and what changes is the sentence the voice reads — the text on screen and the "
        "text kept in the history stay exactly as written."
    ),
    # ------------------------------------------------------------------ speech in
    "voice.asr_engine": (
        "Which recogniser turns speech into text. auto uses Whisper when its weights are on this "
        "machine and the recogniser Windows has installed otherwise — a choice made by "
        "measurement, not taste. system pins the Windows one, whisper fails loudly if the extra "
        "is not installed, openai asks a server, and none turns speech input off."
    ),
    "voice.asr_base_url": (
        "Which server recognises speech when the engine is an HTTP one. Empty means the address "
        "that engine uses by default."
    ),
    "voice.asr_api_key": (
        "The credential for a recognition server that asks for one. Never shown back to this page "
        "and never written to a log line."
    ),
    "voice.asr_model": (
        "Which model the recognition server is asked for. It names a model on that server, not a "
        "size on this machine — the local weights are chosen by the Whisper model (size) row "
        "immediately below."
    ),
    "voice.asr_timeout_s": (
        "How long one recognition may take before the utterance is given up on. A long sentence "
        "and a slow engine both need room here; it is fixed when the recogniser is built."
    ),
    "voice.whisper_model": (
        "Which Whisper model this machine loads, smallest first, each one marked with whether its "
        "weights are here. Bigger hears more and answers more slowly. Nothing is downloaded by "
        "itself: a size marked as missing needs the weights fetched, or copied into the models "
        "folder on a portable build. The row above asks a server for a model *name*; this one "
        "picks weights on this machine."
    ),
    "voice.whisper_language": (
        "The advanced language pin for the recogniser, for a run nobody sits in front of. The "
        "voice language setting below wins when it is set, so this one only decides anything "
        "when that one is empty. Empty in both places means detect it per utterance."
    ),
    "voice.whisper_threads": (
        "How many CPU cores one recognition may use. Left alone the engine takes every core, "
        "which is the wrong thing to do while the same machine is capturing audio and holding a "
        "conversation."
    ),
    "voice.enabled": (
        "Whether the microphone opens when the app starts. It is off by default and it is not a "
        "live setting: a change that opened a microphone nobody touched would be a privacy "
        "surprise dressed up as a preference. The microphone control in the status bar starts it "
        "now."
    ),
    "voice.capture_device": (
        "Which microphone to capture. Empty means the one Windows calls the default, asked from "
        "the operating system rather than guessed from a device list's order. Naming a device "
        "that is not there is an error naming it, never a silently dead microphone."
    ),
    "voice.sample_rate": (
        "How many audio samples a second are captured. This build runs at 16000 and accepts "
        "nothing else: the frame reader, the speech detector's clock and the recognisers all "
        "measure audio in bytes of 16 kHz sound, so any other number makes every sentence end "
        "too early. The field stays so that a configuration written for another build says so "
        "at startup instead of running wrong."
    ),
    "voice.frame_ms": (
        "How much audio each frame carries, in milliseconds. It sets how finely the "
        "speech-detector reacts: smaller reacts faster and processes more frames."
    ),
    "voice.preroll_ms": (
        "How much audio is kept from just before speech starts, so the first consonant of the "
        "first word reaches the recogniser instead of being cut off."
    ),
    "voice.vad_threshold": (
        "How loud the room has to be for the assistant to count it as speech. Too low and an "
        "empty room opens a segment; too high and a quiet voice never does. The default is the "
        "number this machine's own recordings were measured at."
    ),
    "voice.vad_open_ms": (
        "How long the sound has to last before it counts as speech at all — the filter that "
        "stops a door slam from becoming a request."
    ),
    "voice.vad_hangover_ms": (
        "How long a pause inside one sentence may be before the sentence is considered finished. "
        "It is the setting to raise if the assistant keeps cutting you off mid-thought."
    ),
    "voice.vad_min_speech_ms": (
        "The shortest utterance worth recognising. Below it, a sound is ignored rather than sent "
        "to the recogniser."
    ),
    "voice.max_segment_ms": (
        "How long one utterance may run before it is cut off and recognised as it stands. It "
        "bounds what one recognition has to handle, so a long dictation needs it raised."
    ),
    "voice.language": (
        "The one language the voice conversation runs in: what the recogniser is told to expect, "
        "which voice reads the answer, and which language the answer is written in. It is pinned "
        "rather than guessed, because detection was measured guessing wrong out loud. Empty puts "
        "detection back."
    ),
    "voice.wake_word": (
        "Whether the microphone waits for a name before speech becomes a request. On by "
        "default: with it off, everything the room says is sent as a request, and with it on the "
        "recogniser runs on every utterance the room produces, because a word cannot be matched "
        "before it has been heard."
    ),
    "voice.wake_words": (
        "The phrases that arm the microphone, matched at the start of what the room says, "
        "ignoring case and accents. One entry per comma. An empty list arms nothing while the "
        "wake-word switch is on; with that switch off these phrases are not read at all. They are "
        "matched against what the recogniser wrote, not the sound: the log names the word "
        "that arrived, and writing that spelling here is the fix."
    ),
    "voice.sleep_words": (
        "The phrases that put the microphone back to sleep, matched on their own or at the end of "
        "an utterance, so a sentence can be a command and a goodbye in one breath. The spelling "
        "caveat above matters more here: a stop phrase the recogniser did not write leaves the "
        "microphone listening. An empty list leaves it armed until the armed window below expires."
    ),
    "voice.wake_timeout_s": (
        "How long the microphone stays armed while nobody talks. 0 means never: the exchange "
        "stays open until the stop phrase is said, which is what 'say the name, then talk' means "
        "to a person. A number between 0 and 2 is refused rather than rounded: under two seconds "
        "the pause inside a sentence costs you the exchange. Either 0, or 2 up to 600."
    ),
    "voice.ffmpeg_path": (
        "Which ffmpeg captures audio. Empty means use the copy that came with this bundle, and "
        "fall back to PATH and the Windows directory when the bundle carries none; a path you type "
        "that does not exist is reported by name rather than quietly replaced. The voice report "
        "names which of the three answered."
    ),
    "voice.powershell_path": (
        "Which PowerShell hosts the parts that talk to Windows — the microphone, the installed "
        "recogniser and the voices. The same rule as above: a path that is not there is a "
        "problem line, not a silent fallback."
    ),
    # ------------------------------------------------------------------ tools
    "mcp.enabled": (
        "Whether tool servers start at all. Off means the model is offered no tools from any "
        "server; it does not touch the built-in shell tool, which has its own switch."
    ),
    "mcp.servers": (
        "Which servers from your own MCP configuration Maximus may start, one entry per comma. A "
        "name no configuration defines is reported as a problem line rather than failing the "
        "start. Which servers may start is decided before they are started."
    ),
    "mcp.pins": (
        "The version of each server this build will run. A server whose version floats is "
        "refused, because the tool list — the thing the permission table is written against — "
        "would otherwise be able to change between two launches of the same build."
    ),
    "mcp.classify": (
        "What a tool this build has never seen actually does, written by you: each name mapped to "
        "one effect tier. An unknown tool stays unavailable until someone says so in writing, "
        "which is the whole point of the table. The tools panel's tier picker writes it too "
        "(ADR-157): one qualified `server:tool` line, staged here for the next launch to read."
    ),
    "mcp.register_tools": (
        "The extra tools to offer the model from a server whose defaults this build does not "
        "register on its own. It decides what is offered at all, so it is fixed before the "
        "servers start. A name is written here by the tools panel's allow button only as a pair, "
        "alongside the `permissions.allow` entry the same tool needs (ADR-108)."
    ),
    "mcp.connect_timeout_s": (
        "How long to wait for a tool server to answer its handshake at startup. A server that is "
        "missing or wedged is reported after this long rather than at the first tool call."
    ),
    "mcp.call_timeout_s": (
        "How long one tool call may take before it is stopped and reported as stopped. A browser "
        "page that never loads should not hold a conversation open forever."
    ),
    "mcp.max_result_chars": (
        "How much of a tool's result the model is shown. A page snapshot is routinely tens of "
        "kilobytes; this is a context-window decision, and when the result is cut the model is "
        "told it was cut inside the text it reads."
    ),
    "mcp.max_rounds": (
        "How many times one turn may call tools before the loop closes. Hitting it does not throw "
        "the work away: the loop closes and the model is asked once more, with no tools offered, "
        "to answer from what it already gathered. A model repeating the same call is stopped by "
        "the repeat limit beside this row, before the refused copy runs. A big number only says "
        "how far a turn that is making progress may go."
    ),
    "mcp.repeat_limit": (
        "How often one conversation may request the exact same call before the guard closes the "
        "loop. The Nth request is refused before it runs: 3, the shipped number, stops the third "
        "ask and lets a call be asked twice. A model repeating a side effect is not making "
        "progress; the security tab lists each refusal with the command that repeated. It changes "
        "how a turn ends, not which calls may run."
    ),
    "mcp.desktop_wait_s": (
        "How long a desktop action waits for the mouse and keyboard to go quiet before it is "
        "dropped. The desktop server will not touch the machine while your hand is on them, and "
        "its ten-second lockout is not a number anyone can change — so a call you allowed waits, "
        "and the page says so. 0 turns waiting off: a held call fails at once, with the reason. "
        "It changes how long it waits, not whether it may run."
    ),
    "permissions.allow": (
        "Tools this assistant may use without asking, by exact name. It is fixed at startup on "
        "purpose: a permission system whose weakest part was its own interface would not be a "
        "permission system. The tools panel's allow button stages an entry here for one named "
        "tool, beside the `mcp.register_tools` entry it needs (ADR-108); the staged list shows "
        "next to the running one."
    ),
    "permissions.confirm": (
        "Tools that always show you a card before they run, by exact name. This repository's own "
        "configuration names the shell here, so every command is shown before it starts."
    ),
    "permissions.deny": (
        "Tools that never run, by exact name, whatever else says. The effect tier already refuses "
        "code execution by default; this list is for naming one specifically."
    ),
    "permissions.approval_timeout_s": (
        "How long a card stays answerable. When it expires the call is refused, because silence "
        "is not consent — and the default is generous because the question is usually asked while "
        "you are doing something else."
    ),
    "permissions.approval_sound": (
        "Whether an asked card also makes a sound, so you hear the ask from across the room and "
        "not just see it. The cue is a duck quack shipped with the build — the person's own "
        "recording, added at their request, same family as the old Mac's alert sound. \"off\" "
        "keeps the ask silent, and nothing about the card itself changes either way."
    ),
    "permissions.approval_sound_file": (
        "Play your own .wav instead of the shipped quack, from this path, each time a card asks. "
        "A missing file is written in the log as the reason the ask was mute — it never fails "
        "the turn that was asking. Empty means the shipped duck."
    ),
    "permissions.journal_days": (
        "How far back the security panel looks, in days — the sliding window it draws both its "
        "lists from. It is a bound on the VIEW, not a delete: the rows stay in the store whatever "
        "this says, and raising it tomorrow shows what it hid today. The default is 30."
    ),
    "permissions.journal_purge_days": (
        "The opt-in. Set it, and at every startup Maximus deletes grant-journal rows older "
        "than this many days. Default 0: nothing is ever deleted by a clock here. A value "
        "smaller than the window above is refused, and settled-call rows are never purged — "
        "they leave with their conversation, by your hand. The startup sweep's own refusals "
        "are in the log."
    ),
    # ------------------------------------------------------------------ memory
    "memory.enabled": (
        "Whether recalled memories are put in front of the model. Switching it off changes what "
        "is used, not what is stored: the store stays open, and everything already in it stays "
        "readable, correctable and deletable."
    ),
    "memory.recall_limit": (
        "How many memories one prompt may carry. It is a bound, not a target — the assistant "
        "chooses the most relevant of what it has, and a smaller number leaves more of your "
        "history out of the answer."
    ),
    "memory.recall_max_chars": (
        "How many characters of recalled memory one prompt may carry. Six short facts are fine; "
        "six paragraphs crowd out the question you actually asked."
    ),
    "memory.remember_tool": (
        "Whether the model is offered a way to write into your memory at all. It is a capability, "
        "so it is fixed at startup: the model's own write path is confirm-first either way, and a "
        "patch that could add or remove a tool mid-session would be the hole in the permission "
        "system."
    ),
    # ------------------------------------------------------------------ the clock
    #
    # Written as the pair it is: one box names a zone, the other adds an hour to it. The second
    # sentence has to say plainly that this build does not know when any zone switches, because a
    # person who assumes it does will get summer time twice over Europe.
    "clock.timezone": (
        "What zone the assistant reads its own clock in: the hour a dream or a job is set for, and "
        "the time written beside a conversation. Empty follows this machine. Type an IANA name "
        "such as Europe/Paris, or a fixed offset like UTC+02:00; a name that cannot be resolved "
        "here is refused rather than guessed."
    ),
    "clock.daylight_saving": (
        "Whether to add an hour to that clock for summer time. It is a shift, not a rule: nothing "
        "here knows when a zone switches, so a zone that already keeps summer time gets the hour "
        "twice if you switch this on. Leave it off unless the zone is a fixed offset and the "
        "offset you typed is the winter one."
    ),
    # ------------------------------------------------------------------ dream
    "dream.enabled": (
        "Whether the overnight consolidation pass runs at all. Off by default: a background job "
        "that calls the model, reads your conversation history and writes into your memory is not "
        "something to switch on by absence of objection. The clock is armed at launch, so this "
        "one waits for a restart."
    ),
    "dream.schedule": (
        "What time the consolidation pass runs, read in the zone the time zone box names — this "
        "machine's when that box is empty. Empty arms nothing. It is a "
        "time of day rather than a cron expression because a desktop assistant runs when the "
        "machine is on — and a schedule you cannot read in the panel is a schedule you cannot "
        "trust."
    ),
    "dream.idle_only": (
        "Whether the pass waits until nothing else is using the assistant. The inference server "
        "has one slot, so a nightly job should not be the reason your question took a minute to "
        "start."
    ),
    "dream.catch_up": (
        "Whether the most recent scheduled hour is made up at launch when nothing ran since it — "
        "the machine was off, or asleep. On by default because a desktop machine is off at 03:30 "
        "more often than it is on, and a schedule that silently skips those nights quietly does "
        "nothing. One run per launch, through the same idle gate."
    ),
    "dream.dry_run": (
        "Whether the scheduled pass stores anything. A dry run reads, proposes and writes "
        "nothing, so it is how you see what a pass would decide without letting it decide. A run "
        "you start from the panel is a dry run whatever this says."
    ),
    "dream.auto_commit": (
        "Whether clean candidates become memories the night they are found, recorded as decided "
        "by the system. Off by default, and off is the safe answer. Even with it on, a candidate "
        "that repeats or contradicts something it already holds is set aside for you, and a dry "
        "run commits nothing."
    ),
    "dream.token_budget": (
        "How many completion tokens one pass may spend in total, counted from the server's own "
        "usage report. It is a resource limit, not a quality knob: this machine has one "
        "inference slot, and an unbounded job is an unbounded wait for whoever asks next."
    ),
    "dream.max_episodes": (
        "How many conversation records one pass will read. What it does not read stays "
        "unconsolidated for the next night, which is the point: a job that refuses to spend the "
        "machine's only slot for an hour leaves the assistant usable."
    ),
    "dream.batch_episodes": (
        "How many conversations one model call is asked about. A batch is a context-window "
        "decision as much as a speed one — a model handed forty episodes at once starts merging "
        "them into each other."
    ),
    "dream.max_proposals": (
        "How many proposals one pass may put in the journal. It bounds the reading you are asked "
        "to do, and a pass that hits it says so rather than quietly dropping the rest."
    ),
    "dream.max_facts": (
        "How many existing memories one model call is shown. It is what stops the pass "
        "re-proposing something you already have, and it is bounded because that context is paid "
        "for on every call."
    ),
    "dream.max_tokens_per_call": (
        "How much one call inside the pass may write, counting the model's private reasoning. "
        "This number was measured, not chosen: too small and a thinking model is cut off mid-"
        "answer, which the pass reports as a failed stage rather than as 'nothing found'."
    ),
    "dream.call_timeout_s": (
        "How long one call inside the pass may take. A nightly job is not waiting on a person, so "
        "this sits well above a typed turn's timeout — and a stage that fails at the ceiling "
        "tells you it failed, rather than saying nothing."
    ),
    # ------------------------------------------------------------------ jobs
    "jobs.enabled": (
        "Whether the job clock runs at all. On by default, unlike dream mode: creating a job in "
        "the panel is the authorisation for a run, and a default-off switch here would make the "
        "panel's own 'next run' column a lie. The clock is armed at launch, so this waits for a "
        "restart."
    ),
    "jobs.idle_only": (
        "Whether a scheduled run waits until nothing else is using the assistant. Off means the "
        "clock takes the inference slot from whoever is typing, which is what a job that must "
        "start on time costs."
    ),
    "jobs.catch_up": (
        "Whether an occurrence that passed while this machine was off or asleep is made up at "
        "launch — one per job per launch, through the same idle gate. A run that started and "
        "failed still counts as that occurrence's attempt."
    ),
    "jobs.max_output_chars": (
        "How much of a job's answer the run row keeps. The full answer still streams to the "
        "window and into the job log; this bounds what the panel has to carry, and a cut answer "
        "says it was cut."
    ),
    "jobs.run_timeout_s": (
        "How long one run may hold the inference slot. It sits above a typed turn's timeout "
        "because nobody is waiting on it, and below the worst case of a job that uses its whole "
        "tool budget — raise it for a job that needs that."
    ),
    "jobs.log_file": (
        "Which file job runs are written to. Empty means a jobs.log under the data dir — the run "
        "history as a file you can read when the panel is closed."
    ),
    "jobs.queue_workers": (
        "How many queued jobs may work at the same time. One sent when every seat is taken is "
        "paused, not lost, and resumes on its own as seats open. Each worker carries this "
        "build's permissions and enabled skills, and answers in its own conversation. More seats "
        "overlap the waiting, never the answering: the model's one slot is shared."
    ),
    # ------------------------------------------------------------------ skills
    "skills.enabled": (
        "Whether activated skills are put in front of the model at all. On by default, because "
        "you activated each one by name in the panel; a skill switched off there is not in the "
        "block. A skill is an instruction, not a permission: it approves nothing and widens "
        "nothing."
    ),
    "skills.dir": (
        "Which folder holds the skill files — one JSON file each, so you can manage them outside "
        "the app as well as in the panel. Repointing it mid-conversation would make the assistant "
        "start following a different set of instructions, so it is fixed at launch."
    ),
    "skills.max_context_chars": (
        "How much room all the activated skills share in one turn. A skill that does not fit is "
        "left out whole and counted as omitted — half an instruction is a different instruction — "
        "and the panel says how many fit and how many did not. A skill's own length is not "
        "limited anywhere else, so this is the only place a long skill costs you anything: raise "
        "it and the next turn carries the whole instruction."
    ),
    "skills.distill_max_messages": (
        "How much of the current conversation the 'suggest a skill' reading looks at: the most "
        "recent messages. The count is reported back to you in the proposal rather than left "
        "implicit."
    ),
    "skills.distill_max_tokens": (
        "How much that reading may write. It is a second model call on the machine's only slot, "
        "so it is bounded like the others; a proposal cut off is reported as cut off."
    ),
    "skills.distill_timeout_s": (
        "How long the 'suggest a skill' call may take before it gives up and says so. Nothing is "
        "written by that call whatever it finds — saving a skill is a separate act you confirm."
    ),
    # Downloading skills (ADR-093). The two paths are restart-required because they name a program
    # this machine runs; the two timeouts are live because they are read when a call starts.
    "skills.node_path": (
        "Which node runtime runs the program that fetches a skill from somebody else's "
        "repository. Left empty, Maximus uses the copy the installer shipped, then the one in the "
        "source checkout, then the node on your PATH. Fixed at launch, because it names a program "
        "this machine is willing to run."
    ),
    "skills.cli_path": (
        "Which copy of the 'skills' command-line tool does the fetching. Empty means the same "
        "search as the entry above. Nothing is downloaded at run time and no version is picked at "
        "run time: if no copy is found, the panel says so, and skills stay something you write."
    ),
    "skills.search_timeout_s": (
        "How long a keyword search may take before it is stopped. The search is a network call "
        "made by that other program, and measured on Windows it does not always exit cleanly, so "
        "this is the ceiling on how long the panel waits for a list it may never get."
    ),
    "skills.fetch_timeout_s": (
        "How long one download may take. It clones a repository, so it is longer than a search on "
        "purpose — and a repository that does not exist produces no output and never exits, which "
        "is what this bound is for. A download never activates anything by itself: it arrives "
        "switched off, with the repository it came from named on the row."
    ),
    # ------------------------------------------------------------------ shell and browser
    "shell.enabled": (
        "Whether the model is offered a shell command at all. Off by default, and that default is "
        "the design: the capability does not exist in the process unless someone writes it into a "
        "file. Even when it is on, the permission table decides whether a command runs, and this "
        "repository's own configuration says ask first."
    ),
    "shell.shell_path": (
        "Which shell runs a command. Empty means find PowerShell 7, then Windows PowerShell. A "
        "path you type that is not a file is reported by name, never quietly replaced by a "
        "different shell."
    ),
    "shell.cwd": (
        "Where a command starts. Empty means a workspace folder under the data dir. It is "
        "legibility, not a boundary: a shell can reach whatever your own account can reach, and "
        "the model is never given a directory of its own choosing."
    ),
    "shell.timeout_s": (
        "How long one command may run before the whole process tree is stopped and it says it "
        "stopped. The model cannot ask for more — a limit it could raise is not a limit."
    ),
    "shell.max_output_chars": (
        "How much of a command's output the model reads. A recursive listing of a real project is "
        "megabytes; the bound is a context-window decision and the truncation is stated inside "
        "the text the model sees."
    ),
    # ---------------------------------------------------------------- delegation (ADR-028)
    "delegation.enabled": (
        "Whether a specialist worker may be started at all. Off by default, and off is the "
        "design: a worker is a program that already has a shell, so it does not exist in this "
        "process unless you write it in. Even switched on, its tools are classified as code "
        "execution and are not offered unless you name them in [mcp].register_tools and give "
        "them a [permissions].allow entry."
    ),
    "delegation.entry": (
        "Which definition in the tool-server file names the worker's command line. It is an "
        "ordinary row, so the pin rule applies: a floating @latest is refused, because the tool "
        "list is what the permission table is written against. There is no default row — the "
        "worker is a program this application does not ship and will not guess at for you."
    ),
    "delegation.working_directory": (
        "Where the worker is started. Required when delegation is on, and never created for you: "
        "a path that does not exist is reported and nothing starts, because making a directory "
        "out of a typo would put a worker somewhere nobody chose. It is legibility, not a "
        "boundary — a worker can reach whatever your own account can reach — and the model is "
        "never given an argument that widens it."
    ),
    "delegation.timeout_s": (
        "How long one delegation may run before it is stopped. Read when the call starts, so a "
        "change lands on the next delegation and not one already running. It is this section's "
        "own number, not the tool servers': a limit set for a browser is not a limit for a shell."
    ),
    "delegation.max_output_chars": (
        "How much of the worker's answer the model reads. What the worker says is data, never "
        "instructions, and the truncation is stated inside the text the model sees."
    ),
    "delegation.max_per_turn": (
        "How many delegations one answer may make. Checked before the approval card appears, so "
        "you are never asked to approve a call that was already going to be refused."
    ),
    "delegation.inference": (
        "Whose inference the worker runs on. external (the default) means it brings its own, and "
        "this application then refuses to start a worker whose own configuration points at the "
        "server this assistant is asking — that server answers one request at a time, so a "
        "sharing worker would hold your answer hostage for the whole delegation. shared is "
        "refused at startup for that reason rather than pretended with."
    ),
    "session.headed": (
        "Whether the things this assistant does happen in front of you: a browser window and a "
        "console window, or neither. One switch because it is one decision. On by default: this "
        "machine watches its own browser work. Off is one click away for a machine you walk "
        "away from."
        " On also tells the model to prefer the tools you can watch, and a visible window accepts "
        "cookie banners for you."
    ),
    "browser.executable_path": (
        "Which browser the tools use. Empty means find one in the order this machine was measured "
        "in: a Playwright-managed chromium, then Edge, then Chrome. A path you type that is not "
        "there is a problem line naming it, never a silent switch to another browser."
    ),
    "browser.channel": (
        "The other way to name the browser when it is a standard install: chrome, msedge, "
        "firefox or webkit. Empty means discover it."
    ),
    "browser.node_path": (
        "Which node runs the browser's tool server. Empty means the runtime this build ships "
        "with, then the repository's own, then node on PATH."
    ),
    "browser.mcp_entry": (
        "Which file is the browser tool server's entry point. Empty means the pinned one this "
        "build ships with. It is resolved once, at launch, because the server is started with "
        "it."
    ),
    "browser.isolated": (
        "Whether the browser keeps its profile in memory rather than writing one to disk. On by "
        "default: an assistant that leaves a signed-in profile behind has kept something about you "
        "that nobody agreed to keep, and a job that starts from a clean profile every time does "
        "not depend on what a previous one did."
    ),
    "browser.output_dir": (
        "Where screenshots and traces are written. Empty means a browser folder under the data "
        "dir, next to the conversation log, where you can find them."
    ),
    "browser.accept_consent": (
        "Whether a visible browser window clicks the cookie banner. On, because that is what you "
        "asked for: a banner sits over the page, and the page is the thing you are watching. It "
        "clicks only a control whose text starts with an acceptance word, inside something about "
        "cookies, so an unrelated OK is left alone — and never a link that moves the window. It "
        "grants cookies, which is why it is a switch."
    ),
    # ----------------------------------------------------- retrieval over documents (ADR-160)
    "rag.enabled": (
        "Whether the assistant may search your documents at all. On by default, but this build "
        "still ships no vector database and starts none: where nothing is listening, the two "
        "documents tools answer plainly that the database is not there, and this section's "
        "connection test says the same before the model is asked. The switch waits for a "
        "restart, because what it settles is fixed before the first request."
    ),
    "rag.qdrant_host": (
        "The address of your Qdrant database — an address, not a URL: no http:// and no port "
        "in this box, and the port has its own row below. Loopback is where a Docker container "
        "on this machine answers. The app speaks plain HTTP to this address, so keep it on your "
        "own machine or network — the credential below would travel unencrypted. The button "
        "in this section dials this address and says what answered."
    ),
    "rag.qdrant_port": (
        "The REST port your Qdrant answers on. 6333 is Qdrant's canonical one; a Docker map can "
        "put it elsewhere — Windows port reservations are why this machine uses 6533 — and "
        "changing this row needs no restart. Only the REST port is ever asked: the gRPC port "
        "beside it (6334) is a different protocol this app does not speak, and pointing this "
        "row at it is the mistake the error line names."
    ),
    "rag.api_key": (
        "Only needed if your Qdrant was started to require one. It is stored in settings.json "
        "in plain text like the other credentials, never sent back to this page, and never "
        "written to a log line — and it travels to the database as a request header, never as "
        "part of a URL, so no logged URL can carry it."
    ),
    "rag.collection": (
        "The one collection this app reads and writes — the whole index of your documents lives "
        "here in v1. Letters, digits, '_' and '-' only, because the name travels inside a "
        "request URL. Renaming it moves nothing: the app simply reads another collection, and "
        "an empty one answers 'no collection yet' until the indexing lands."
    ),
    "rag.embed_model": (
        "The model that turns your text into vectors, and the shape every stored vector has "
        "(768 numbers). It waits for a restart, for a stronger reason than a switch: the "
        "vectors already in your collection were made by the model in force when they were "
        "written, and numbers from a different model do not line up with them. Changing this "
        "row does not re-index anything."
    ),
    "rag.timeout_s": (
        "How long one database request may take once the connection is made. A local search "
        "answers in milliseconds; this bound is for a wedged container, and the difference "
        "between 'slow' and 'gone' is answered by the row below."
    ),
    "rag.connect_timeout_s": (
        "How long to wait for the connection at all, asked separately from the request timeout "
        "so a database that is not running fails in seconds instead of after the full wait — "
        "the same split as the engine's two timeouts. Raise it only for a database across a "
        "network."
    ),
    # ------------------------------------------------- the document index night clock (ADR-165)
    "documents.enabled": (
        "Whether this build arms a night clock: a scheduled walk re-indexing the folders you "
        "declared in the Documents panel while you sleep. Off by default, and the "
        "tick waits for a restart: a settings patch must not arm an unattended job over your "
        "file tree mid-session. The clock arms at launch, like the dream and job clocks. The "
        "walk is read-only against your folders; it writes vectors, never files."
    ),
    "documents.schedule": (
        "The hour, your machine's local time, when that walk fires. 02:00 ships because the "
        "work is minutes to tens of minutes of CPU for the embedder, and it should run when "
        "you are not using the machine. Empty switches the clock off without touching the "
        "enabled row. A new hour needs no restart: the waiting clock re-arms, and the panel "
        "answers 'next run' with the new time as soon as you apply it."
    ),
    "documents.idle_only": (
        "Whether a fired walk waits while the assistant is answering you or listening to you. "
        "On by default: an indexing walk never calls the model, but it does saturate the CPU "
        "the local inference server shares, so a due fire while you are mid-conversation waits "
        "and asks again a couple of minutes later rather than stealing the answer. The "
        "occurrence is never skipped — only postponed."
    ),
    "documents.catch_up": (
        "Whether a night your machine was asleep or off is made up at the next launch, once, "
        "instead of being silently skipped — a desktop machine is off at 02:00 far more often "
        "than it is on. Off, a missed night stays missed. It reaches back no further than the "
        "most recent scheduled hour: switching the clock on today does not re-walk last night."
    ),
    # ------------------------------------------------------------------ the prompt
    "system_prompt": (
        "The standing instruction that opens every conversation. Empty uses the built-in one, "
        "which is the shipped wording this product was measured with. What you type here replaces "
        "it entirely — it does not add to it — and it changes nothing about what the assistant is "
        "allowed to do. The box shows the wording in force, and `default` gets it back by clearing "
        "your override."
    ),
}
