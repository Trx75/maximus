================================================================================
 Maximus - portable build
================================================================================

 This folder is the whole application. It needs no Python, no Node.js, no Rust
 and no Visual Studio. The only thing it may need from Windows is the WebView2
 runtime, which Windows 11 already has (section 3 says how to check).

 Start it with:

     start.ps1                 check the machine, report what was found, open
                               the window
     start.ps1 -CheckOnly      check and stop, without starting anything

 Or double-click maximus.exe. start.ps1 is the better route, because when the
 window does not appear it names the reason instead of leaving you with nothing.

 If PowerShell refuses to run the script, allow it for this one process:

     powershell -ExecutionPolicy Bypass -File .\start.ps1


--------------------------------------------------------------------------------
 1. WHAT IS IN THIS FOLDER
--------------------------------------------------------------------------------

     maximus.exe              the window. It also starts the backend and stops it
                             again when you close the window.
     maximus-backend\         the assistant itself: a frozen Python program, with
                             its own interpreter and libraries inside
                             maximus-backend\_internal. Nothing here is shared
                             with anything installed on the machine.
     tools\                  the tools this folder carries its own runtime for.
                             Always: the pinned skills CLI the Skills panel
                             searches and installs from, and skills.cmd; and
                             tools\ffmpeg, the copy of ffmpeg the microphone
                             is opened through, with its licence text and a
                             note naming where those bytes came from
                             (section 7). When the build was made with
                             -Browser, also the pinned
                             Playwright packages and two .cmd wrappers
                             (playwright-mcp.cmd, playwright-cli.cmd). One
                             node.exe runs all of them - section 6b is what the
                             skills half of that folder is for. When the build
                             was made with -McpTools, also tools\mcp\python: a
                             Python of its own with the shipped tool server
                             in it, and one more .cmd wrapper (section 6c).
     maximus-backend\help\    the manual: the reference pages and the guides, written for
                             someone who has never seen this application - the header at
                             the top of this file says how many pages this build carries.
                             The "help" chip in the
                             window's top bar opens them in your own browser. They
                             are ordinary files, so they open from the file manager
                             too - help\index.html - which is the way to read them
                             if the window itself will not open. No network, nothing
                             to install.
     readme.txt              this file.
     start.ps1               the checker and launcher.
     THIRD-PARTY-NOTICES.md  the licence texts of everything compiled or bundled
                             into it: Python distributions, npm packages and
                             Rust crates. Read it if you redistribute this
                             folder; it is part of what makes that legal.

 The layout is not a choice. The window looks for the backend at
 "<folder>\maximus-backend\maximus-backend.exe" and nowhere else, so moving a
 folder out of this arrangement breaks it.


--------------------------------------------------------------------------------
 2. WHAT THE MACHINE NEEDS
--------------------------------------------------------------------------------

     A 64-bit Windows 10 or 11.
     Disk: the "this folder" line in the header at the top of this file names the
     size of the build you are holding. It varies a lot - the optional parts
     (section 1) are most of it, and a build without them is a fraction of a
     build with them.
     WebView2 runtime - usually already present (section 3).
     Nothing else. The microphone's ffmpeg comes inside this folder, at
     tools\ffmpeg\ffmpeg.exe; a build made with -NoFfmpeg carries no such
     folder and then needs an ffmpeg on the machine, which section 7
     explains.

 Not needed, and worth saying plainly because it surprises people:

     Python        the backend is frozen; it carries its own interpreter.
     Node.js       the tools in tools\ carry their own node.exe.
     Visual C++    the C runtime travels inside maximus-backend\_internal.
     A network     nothing is contacted unless you point an engine at one.

 start.ps1 checks all of this and prints one line per check.


--------------------------------------------------------------------------------
 3. FIRST RUN
--------------------------------------------------------------------------------

 1. Copy the whole folder somewhere writable - your desktop, D:\Maximus,
    anywhere. It does not need Administrator, and it writes nothing to
    Program Files or to the registry.

 2. Windows may have marked the files as downloaded. If the window is blocked
    with a "Windows protected your PC" screen, choose "More info" and then
    "Run anyway", or unblock the whole folder from PowerShell:

        Get-ChildItem -Recurse | Unblock-File

    There is no code signature on this build. That is a fact about the build,
    not a warning about this copy: it was built locally and never signed.

 3. Run start.ps1. It reports what it found and then opens the window. The
    first launch takes a few seconds longer than later ones, because the
    backend creates its data directory (section 5).

 4. WebView2. If start.ps1 says no WebView2 runtime was found, install the
    Evergreen runtime once:

        https://developer.microsoft.com/microsoft-edge/webview2/

    Windows 11 ships it. On Windows 10 it is normally there through Edge.


--------------------------------------------------------------------------------
 4. CHOOSING THE MODEL THAT ANSWERS
--------------------------------------------------------------------------------

 This is the section that matters on a new machine. Maximus does not answer
 anything by itself: it asks a model, and the default address it asks belongs
 to a server this particular machine happened to be running when the build was
 made. On a different machine, that address is probably empty.

 The default is the "strata" engine at http://127.0.0.1:8080. If nothing is
 listening there, the window opens, everything looks fine, and no answer ever
 arrives. start.ps1 warns you about exactly this case.

 Four ways to point it somewhere else, easiest first.

 a) Ask start.ps1, for this launch only:

        .\start.ps1 -Engine ollama
        .\start.ps1 -Engine anthropic -Model claude-sonnet-5-5
        .\start.ps1 -Engine openai
        .\start.ps1 -Engine custom -BaseUrl http://127.0.0.1:8080/v1

 b) Set the environment before starting, which is what start.ps1 does for you:

        MAXIMUS_LLM_ENGINE      strata | anthropic | openai | ollama | custom
        MAXIMUS_LLM_BASE_URL    the address to ask
        MAXIMUS_LLM_MODEL       which model name to send; leave it unset and the
                               engine's own model list decides
        MAXIMUS_LLM_API_KEY     the key, for any engine

    The vendors' own variables are read too, but only for the engine actually
    selected, and only when MAXIMUS_LLM_API_KEY did not already name one:

        ANTHROPIC_API_KEY      when the engine is anthropic
        OPENAI_API_KEY         when the engine is openai
        ANTHROPIC_BASE_URL     when the engine is anthropic and no address was
                               written anywhere else

    So a machine already wired for one of those vendors works without any
    Maximus-specific setting.

 c) In the running window: the settings panel names the engine, the address,
    the model and the key. Changing the engine or the address needs a restart,
    which the panel asks for. A key entered here is stored in the data
    directory and is never sent back to the page.

 d) In the config file, for settings that should survive every launch:
    create %LOCALAPPDATA%\Maximus\config.toml

        [llm]
        engine = "ollama"
        model  = "qwen3:8b"

    The address each engine uses when you leave base_url empty:

        strata      http://127.0.0.1:8080
        anthropic   https://api.anthropic.com/v1
        openai      https://api.openai.com/v1
        ollama      http://127.0.0.1:11434
        custom      (no default - you must give one)

 Keys are never printed by start.ps1 and never written to the log. The log
 scrubs anything that looks like a credential, and the settings panel reports
 only that a key is stored and where it came from.


--------------------------------------------------------------------------------
 5. WHERE YOUR DATA GOES
--------------------------------------------------------------------------------

 By default, %LOCALAPPDATA%\Maximus - that is
 C:\Users\<you>\AppData\Local\Maximus:

     maximus.db        the conversation, the memory, the jobs and their run log
     logs\maximus.log  what happened, including every tool call
     logs\jobs.log    the same, for scheduled jobs
     browser\         the profile the browser tools run under, when they ran
     settings.json    what the settings panel changed, when it changed something
     mcp_servers.json tool servers this build owns, added from the panel
     config.toml      only if you write it yourself

 A first launch writes maximus.db, both logs and browser\; the other files
 appear when they are first used.

 Everything is per-user and inside your profile. Deleting the folder removes
 all of it. To keep a test run out of your real history, point it elsewhere:

     .\start.ps1 -DataDir D:\maximus-trial


--------------------------------------------------------------------------------
 6. BROWSER TOOLS
--------------------------------------------------------------------------------

 If this folder has a tools\ directory, the assistant can drive a browser: open
 a page, read it, click, type. It uses the pinned Playwright server inside
 tools\, started with the node.exe inside tools\, so nothing has to be
 installed.

 It still needs a browser to drive, and it looks for one in a fixed order:

     1. a browser staged inside this folder, tools\ms-playwright - only a build
        made with -BrowserCache has one, and it comes first precisely so that a
        downloaded folder behaves the same on every machine;
     2. the Playwright cache this Windows account already has -
        %LOCALAPPDATA%\ms-playwright, or PLAYWRIGHT_BROWSERS_PATH if you set it;
     3. Edge, then Chrome, where they are normally installed.

 The first one found is the one used, newest chromium build first within a
 cache. start.ps1 prints which one that is, and warns when there is none - so a
 build with no staged browser still works on any machine that has Edge, Chrome,
 or a Playwright cache left behind by some other tool.

 Browser tools are gated the same way every other tool is: each call is
 classified by name and decided per call, the two tools that execute arbitrary
 code are refused unless you name them in [mcp].register_tools, and a tool that
 leaves the machine (uploading a local file to a page) asks first.

 Tool servers are also read from what you already configured, in
 %USERPROFILE%\.claude.json (or the directory CLAUDE_CONFIG_DIR points at).
 Maximus reads that file and never writes it. A server is only started if it is
 named in [mcp].servers, and a package version that floats is refused rather
 than started.

 To switch the whole tool layer off for one run:

     .\start.ps1 -NoBrowser


--------------------------------------------------------------------------------
 6b. SKILLS YOU DID NOT WRITE
--------------------------------------------------------------------------------

 The Skills panel can search a public index of skills other people published
 and install one. The program that does it is in this folder already, at
 tools\node_modules\skills, run by the node.exe beside it; start.ps1 prints one
 line confirming it starts. A search asks the index a question and writes
 nothing. An install clones one repository into your data directory. Nothing is
 fetched unless you pressed the button.

 What that design refuses, in the panel's own words:

   - a downloaded skill arrives switched off. Installing puts a stranger's
     instructions in a folder; only switching it on puts them in front of the
     model;
   - "update" re-fetches that one skill and compares it with the copy this
     machine installed. If the text changed, the skill is switched off and both
     hashes are shown, rather than the change being taken on trust;
   - an update refuses outright if you edited the prompt by hand, instead of
     overwriting your edit;
   - a skill folder that arrived with extra files says how many. They are
     counted and never read, and nothing inside a skill folder is ever run.

 The index is a list of addresses, not a vetted catalogue: it names who
 published a skill and how many people installed it, and that is everything it
 knows. The panel prints the address of every result so you can look before you
 fetch.

 To use a copy of the CLI you installed yourself instead of the staged one, set
 [skills].cli_path and [skills].node_path in config.toml.


--------------------------------------------------------------------------------
 6c. THE TOOL SERVER
--------------------------------------------------------------------------------

 The tool servers panel lists the one server that comes written into this
 build: windows-mcp, which moves the real mouse and keyboard and reads the
 screen. It is
 listed switched off, and its process does not start until you press "turn on"
 in that panel. What each of its tools may do is decided one tool at a time -
 the desktop server's PowerShell tool is refused outright, whatever the row
 says - and the help page maximus-backend\help\tools.html is the long version.
 (There used to be a second shipped row, google-search. It left the product on
 2026-11-14; if a build before that date wrote its row into your settings, the
 first start of this build removes that row and says so in the log.)

 A build made with -McpTools carries the Python environment it runs
 out of, under tools\mcp\python. The command line printed under the row names
 that interpreter, so switching it on starts a process out of this folder:
 nothing to install, nothing to download, no network. windows-mcp.cmd starts
 the same server from a terminal.

 A build made without it still lists the row, and its command line says
 uvx - which means uv has to be installed on this machine, and the pinned
 package is fetched the first time it starts. start.ps1 prints which
 of the two cases this folder is, under "tool servers".

 If you move this folder to another drive or another machine, the rows follow
 it: the next start notices the interpreter they name is no longer there,
 points them at the one in the folder they are in now, and says both paths in
 the log. A row you edited yourself is never touched.


--------------------------------------------------------------------------------
 7. VOICE AND SHELL
--------------------------------------------------------------------------------

 Both are off or minimal on a fresh install, on purpose:

     Voice        off until you turn the microphone on. What hears you then
                  depends on what this bundle carries, and the header above
                  says which of the two it is:

                  The default build carries the open recogniser and its
                  weights next to the backend, and it is what Maximus uses.
                  It hears many languages; [voice] language says which one to
                  expect, and it defaults to fr.

                  A build made with -NoWhisper uses the recogniser built into
                  Windows, and Maximus asks Windows for the one that speaks
                  [voice] language. If your Windows has no speech pack for
                  that language, the voice panel says so and names what you
                  do have; the same answer is on the command line:

                      maximus-backend\maximus-backend.exe voice

                  Three ways forward: install that language's speech pack in
                  Windows, set [voice] language to a language your Windows
                  already speaks, or use a build that carries the open
                  recogniser - which every build does unless it was made with
                  -NoWhisper.

                  A build that carries the recogniser can also hear through a
                  different size than the one that shipped. The settings panel
                  lists every size this build knows, marks each one with
                  whether this install has its weights, and says so before a
                  launch that would use one it does not have. Nothing is ever
                  downloaded by itself.

                  To add a size, fetch it on a machine that has Python and
                  network access, then copy the folder it produced:

                      models--Systran--faster-whisper-medium

                  into %LOCALAPPDATA%\Maximus\models\whisper - the folder, with
                  its snapshots directory inside it, not the files loose. That
                  directory is searched before the weights that shipped beside
                  the backend, and it survives replacing this folder. The same
                  name goes in config.toml, and the panel writes it for you:

                      [voice]
                      whisper_model = "medium"

                  Sizes, roughly: tiny 75 MB, base 145 MB, small 484 MB,
                  medium 1.5 GB, large-v3 3.1 GB. All five were measured on
                  the machine this folder was built on - six spoken
                  sentences, content words heard and the time to answer one:

                      tiny      83%      0.7 s
                      base      92%      1.5 s   (the default)
                      small     94%      4.4 s
                      medium    97%     11.8 s
                      large-v3  94%     21.8 s

                  Bigger is slower, and not automatically better: large-v3
                  costs twice medium and heard fewer of those words than it
                  did, while sounding the most confident of the five. Your
                  machine will differ, and the panel lets you try any size
                  you have the weights for and go back.

                  Which recogniser it is does not matter if the microphone
                  itself cannot be opened, and that needs ffmpeg: capture
                  runs through ffmpeg's dshow input. The copy it uses is the
                  one inside this folder, at tools\ffmpeg\ffmpeg.exe - seven
                  libraries sit beside it, with LICENSE.txt and
                  PROVENANCE.txt saying which build these bytes are, under
                  what licence, and where the source is. Nothing has to be
                  installed on this machine for the microphone to work.

                  The order the window looks in is: a path you named in
                  config.toml, then this folder's own copy, then PATH. A
                  machine that installed ffmpeg itself and never named it now
                  gets this copy instead of its own; start.ps1 and the voice
                  panel both print which of the three answered, so that is
                  never something to guess from a path. Name a copy if you
                  want a particular one:

                      [voice]
                      ffmpeg_path = "C:\path\to\ffmpeg.exe"

                  A configured path that is not a file does not fall back to
                  PATH - the backend refuses it rather than quietly picking
                  another copy - so a typo there turns a machine that has
                  ffmpeg into one that does not. start.ps1 reports that case
                  as a FAIL and names the path it was given.

                  A folder built with -NoFfmpeg has no tools\ffmpeg, and then
                  the machine's own copy is what matters: leave ffmpeg on
                  PATH or name it as above. start.ps1 warns when neither is
                  there, and the voice panel says "ffmpeg was not found, so
                  microphone capture is unavailable" - the wake word and
                  dictation stay off rather than pretending to listen.


     Speech out   spoken on this machine, on the CPU, from a voice file that
                  shipped inside this folder:

                      maximus-backend\models\piper

                  Every build carries the two voices the product names - one
                  French, one English - unless it was built with -NoPiper, and
                  the header above says which of the two this folder is. Which
                  of them answers follows the language of the answer; the pair
                  is never downloaded by itself, and a build that has no voice
                  does not quietly use the Windows one.

                  Check it without a speaker:

                      maximus-backend\maximus-backend.exe voice --synthesise

                  which loads one voice, synthesises two sentences, and reports
                  the sample rate and the byte count instead of playing them.

                  A -NoPiper build says which half is missing, in the voice
                  panel and in start.ps1. Two ways forward: put the pair in
                  %LOCALAPPDATA%\Maximus\models\piper - fetched by
                  scripts\fetch-piper-voices.py on a machine that has Python and
                  network access, then copied over - or choose "system" in the
                  voice panel, which speaks with a voice your Windows installed.


     Shell        off by default. To let the assistant run commands:

                      [shell]
                      enabled = true

                  Every command still needs your approval the first time a
                  permission rule covers it.


--------------------------------------------------------------------------------
 8. CHECKING IT WORKS
--------------------------------------------------------------------------------

 start.ps1 already checked the machine. To check the running install:

     The window's header shows the engine, the model, the size of its context
     window, the token rate and the latency, and says "Linked" once the
     backend has answered. The port is not in the header - it is chosen at
     launch, and it is in the line start.ps1 prints ("maximus: backend 0.2.0
     on 127.0.0.1:4392 (protocol v1)") and in the log's first lines.

     start.ps1 also prints which document that window loaded, which is the
     difference between "a window opened" and "the application is there":

         ok  the window loaded the page inside the bundle - http://tauri.localhost/

     If that line names a 127.0.0.1 address instead, the window is showing a
     browser error page and section 9 says why.

     The log is %LOCALAPPDATA%\Maximus\logs\maximus.log. A healthy start says
     the version, the port, which tool servers connected and how many tools
     were offered to the model.

     The tool surface, without starting the window:

         maximus-backend\maximus-backend.exe mcp

     which reports what the configuration resolves to, and with --connect
     starts the servers and reports what they advertise.

     The speech surface:

         maximus-backend\maximus-backend.exe voice

     which prints which recogniser this install would hear you with, which
     recognisers your Windows offers and in which languages, every Whisper
     size this build knows with what is missing for the ones it cannot use,
     which voice it would answer with and in which languages, and a problem
     line if [voice] language names a language none of them speaks. Adding
     --synthesise loads one voice and synthesises two sentences, reporting the
     sample rate and the byte count instead of playing them - the check that
     answers "is the speech output broken, or is it my speakers".

     The manual, without the window:

         start.ps1 -Help

     opens maximus-backend\help\index.html in your default browser and stops -
     it starts nothing and checks nothing. The window's "help" chip does the
     same thing from inside the application. start.ps1 reports the folder in
     its "the bundle" section: if it says there is no help folder, the window
     shows no help button, and that is a missing file rather than a broken
     button.


--------------------------------------------------------------------------------
 9. TROUBLESHOOTING
--------------------------------------------------------------------------------

 The window never appears, nothing is in the log
     Another Maximus window is already open on this Windows account. Two shells
     cannot share one WebView2 data folder; the second dies with
     "WebView2 error: WindowsError 0x8007139F". Close the other one. This is a
     property of Windows, not damage in this build.

 The window opens and says "127.0.0.1 refused to connect"
     This shell was compiled without its page inside it, so the window is asking
     a development server for one and there is no development server here.
     Nothing you set can fix that, and it is not damage to your machine: the
     backend is running, healthy, on a port the window never reaches. start.ps1
     names it as a FAIL - "the window loaded http://127.0.0.1:5180/ - that is a
     dev server, not the page inside this bundle" - and repeats its summary
     below the launch lines, so a FAIL that only appears once the window is
     open cannot sit under a summary that said 0 FAIL. Whoever built this
     folder has to build it again with scripts\package.ps1, which now refuses
     to ship a shell with no page in it.

 The window opens and no answer ever comes
     No model is listening at the configured address. See section 4. start.ps1
     says "nothing is listening on ..." when that is the case.

 "could not create webview" or a WebView2 error
     Install the Evergreen runtime (section 3).

 The window opens and the browser tools refuse
     None of the three places section 6 looks had a browser. Install Edge or
     Chrome, point [browser].executable_path at one, or rebuild with
     -BrowserCache. start.ps1 prints the paths it searched.

 A tool call is refused with "not registered"
     That tool executes arbitrary code and is refused by default. The message
     names the entry to add - [mcp].register_tools, in config.toml - and says
     the tool still needs a [permissions].allow entry before it can run.

 PowerShell says the script cannot be run
     Execution policy. Run:
         powershell -ExecutionPolicy Bypass -File .\start.ps1

 The backend exits at once
     Read logs\maximus.log in the data directory. A damaged copy of this folder
     is the usual cause; start.ps1 checks the layout and will say so.

 Windows Defender or a firewall complains
     The backend listens on 127.0.0.1 only, on a port chosen at launch, and
     every request needs a token this build's window was given. No inbound
     firewall rule is needed and none should be added.


--------------------------------------------------------------------------------
 10. MOVING IT, COPYING IT, UPDATING IT
--------------------------------------------------------------------------------

 The folder is self-contained and uses no absolute paths. Copy it to another
 machine and it runs, provided that machine has WebView2 and a 64-bit Windows.
 Copy the whole folder, not individual files.

 There is no installer and no uninstaller. Updating means replacing the folder;
 your data is in %LOCALAPPDATA%\Maximus and survives. Removing means deleting
 both.


--------------------------------------------------------------------------------
 11. WHAT THIS BUILD DOES NOT INCLUDE
--------------------------------------------------------------------------------

     No installer, no code signature, no auto-update.
     No licence grant. The source tree declares no licence, so redistribution
     terms are undecided; the third-party notices file is still here because
     the components inside have licences regardless.
     Whatever the header above says was excluded from this particular build
     (the speech recogniser, a staged browser) is excluded, not missing.
     Nothing in this folder phones home. Anything that reaches a network is a
     model endpoint you named, or a page a browser tool opened.
================================================================================
