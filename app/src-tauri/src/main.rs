// Maximus desktop shell.
//
// Its whole job is process and trust management: start the Python backend on an
// ephemeral loopback port, capture the one line that carries its port and session token,
// and hand that to the WebView as a script — never as a URL query, which would put the
// secret in access logs and history. It deliberately uses no Tauri plugins, so the
// webview is granted no capabilities at all (see capabilities/default.json).

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod sidecar;

use std::collections::VecDeque;
use std::io::{BufRead, BufReader};
use std::process::Child;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use tauri::webview::PageLoadEvent;
use tauri::{AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

#[derive(Default)]
struct SidecarState(Mutex<Option<Child>>);

/// Whether the app is going away. The supervisor checks this before restarting a child,
/// because a child that exits because its parent asked it to must not be restarted.
#[derive(Default)]
struct Supervision {
    stopping: AtomicBool,
}

/// How often the supervisor checks on the child. `try_wait` is a syscall, so this is a
/// latency choice rather than a cost one: 250 ms is well inside the window in which a
/// user would notice a restart, and far outside anything that matters for CPU.
const POLL_INTERVAL: Duration = Duration::from_millis(250);

/// Consecutive restarts before the shell stops trying, per failure kind. Without a bound a
/// broken install becomes a process that respawns forever, which looks like a hung app from
/// the outside and fills the log file from the inside. A child that keeps failing to spawn,
/// a crash loop, a restart-request loop and a run of too-healthy deaths each spend their own
/// budget (ADR-151) — they mean different sentences in the log, and sharing one counter let
/// one kind of failure hide the others.
const MAX_RESTARTS: u32 = 5;

/// A child that lived at least this long is treated as a fresh start rather than another
/// crash, so a machine that has a bad afternoon does not lose the app permanently. The
/// slow-death window below is what keeps that rescue from becoming the unbounded respawn
/// this constant's exemption used to be.
const STABLE_UPTIME: Duration = Duration::from_secs(60);

/// A restart the settings panel asked for, taken by a process that lived less than this
/// long, is a settings file that will not settle: the fresh process asks for the restart it
/// is about to be given, forever. The panel's budget reset ("a user who changes their mind
/// twice should not spend it") is for a person; it is not for a loop.
const FAST_REQUEST_UPTIME: Duration = Duration::from_secs(10);

/// How long a healthy backend may stay silent on the handshake pipe. Well past any measured
/// start — imports, model probes, a cold disk, a scanning virus checker — and short enough
/// that a child wedged before its first line is stopped, counted and retried instead of
/// parking the supervisor for the rest of the window's life.
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(120);

/// How many deaths too healthy to count as crashes may fall inside one window before the
/// shell stops trying. Without it a child that crashes every 61 seconds resets the crash
/// budget with its own uptime on every death and respawns forever — the exact failure
/// `MAX_RESTARTS` exists to prevent, wearing STABLE_UPTIME's disguise.
const SLOW_DEATH_WINDOW: Duration = Duration::from_secs(15 * 60);

/// Prune deaths older than the window, record this one, and answer whether the window now
/// holds more than `max` of them. Split out from the constants so the arithmetic gets a
/// test with its own clock instead of fifteen real minutes.
fn slow_deaths_exhaust(now: Instant, deaths: &mut VecDeque<Instant>) -> bool {
    slow_deaths_within(now, SLOW_DEATH_WINDOW, MAX_RESTARTS as usize, deaths)
}

fn slow_deaths_within(
    now: Instant,
    window: Duration,
    max: usize,
    deaths: &mut VecDeque<Instant>,
) -> bool {
    while let Some(front) = deaths.front() {
        let age = match now.checked_duration_since(*front) {
            Some(age) => age,
            // A stamp from the future is not evidence of anything older than the window.
            None => break,
        };
        if age <= window {
            break;
        }
        deaths.pop_front();
    }
    deaths.push_back(now);
    deaths.len() > max
}

fn backoff_ms(attempt: u32) -> u64 {
    match attempt {
        0 => 0,
        1 => 500,
        2 => 1_000,
        3 => 2_000,
        4 => 4_000,
        _ => 8_000,
    }
}

fn gives_up(restarts: u32) -> bool {
    restarts > MAX_RESTARTS
}

fn counts_as_crash(uptime: Duration) -> bool {
    uptime < STABLE_UPTIME
}

/// The exit code that means "the settings panel asked me to restart", not "I crashed".
///
/// A restart-required setting is staged to the settings file and cannot be adopted by a process
/// that read it at launch, so the backend writes the plan, tells the page, and leaves. Starting a
/// process that reads the file from the top is the only way the value ever takes effect.
///
/// ``backend/maximus/__main__.py`` defines the same number from its side; a test below reads that
/// file so a change in either language fails here rather than shipping a restart that comes back
/// as a crash.
const RESTART_EXIT_CODE: i32 = 3;

/// Whether an exit the monitor saw was the restart the app invited.
///
/// ``None`` means "no code to go on" — a child we could not query, or one that died to a signal —
/// and that is treated as a crash. Restarting on a guess is how a crash loop becomes an unbounded
/// respawn with a clean log.
fn was_requested_restart(code: Option<i32>) -> bool {
    code == Some(RESTART_EXIT_CODE)
}

/// The script that hands the WebView its endpoint, kept so it can be replayed.
///
/// Every new document wipes ``window.__MAXIMUS__``. Without a replay the UI sits at
/// "waiting for the backend endpoint" forever: a Vite full reload in development, or a
/// WebView2 process recovering from a crash in production. Measured during M1 validation —
/// reloading the window left it permanently disconnected even though the backend was
/// healthy and the same token was still valid.
#[derive(Default)]
struct SessionScript(Mutex<Option<String>>);

/// wry's own WebView2 switches, which ``additional_browser_args`` replaces wholesale.
#[cfg(debug_assertions)]
const WEBVIEW_DEFAULTS: &str = "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection";

/// Extra WebView2 switches for a development run, when one was asked for.
///
/// A remote-debugging port lets any local process attach to the page and read what the
/// user is looking at, so this is debug-only, off by default, and loopback-only. It exists
/// because the alternative is guessing: scripts/webview-probe.mjs uses it to measure the
/// real window instead of a Chromium stand-in.
///
/// The value has to parse as a port. Anything else means "no extra switches", so the
/// environment can never smuggle arbitrary browser arguments in.
#[cfg(debug_assertions)]
fn devtools_args(requested: Option<&str>) -> Option<String> {
    let port: u16 = requested?.trim().parse().ok()?;
    if port == 0 {
        return None;
    }
    // --remote-allow-origins is what lets a DevTools client connect at all on current
    // Chromium; without it the port answers HTTP but refuses the websocket.
    Some(format!(
        "{WEBVIEW_DEFAULTS} --remote-debugging-port={port} --remote-allow-origins=*"
    ))
}

#[cfg(debug_assertions)]
fn browser_args() -> Option<String> {
    devtools_args(std::env::var("MAXIMUS_WEBVIEW_DEBUG_PORT").ok().as_deref())
}

/// The WebView2 profile folder, which WebView2 names after the app identifier in
/// `tauri.conf.json` (`%LOCALAPPDATA%\<identifier>\EBWebView`).
const WEBVIEW_PROFILE: &str = "dev.maximus.desktop";
/// The same folder under the previous identifier — the name this application had before it was
/// renamed on 2026-10-24 (ADR-090).
const LEGACY_WEBVIEW_PROFILE: &str = "dev.jarvis.desktop";

/// Move the WebView profile onto the new identifier, before anything can open a window.
///
/// The profile is where the window keeps itself: window size and position, zoom, site permissions,
/// and the `localStorage` this app stores its own preferences in. Measured on this machine on
/// 2026-10-24: 341 619 KB under `dev.jarvis.desktop`, against a data directory of 350 KB. Leaving
/// it behind would be the loudest part of the rename — every window preference silently back to
/// defaults, and three hundred megabytes of the old profile orphaned on disk with nothing saying so.
///
/// One `rename`, never a merge: two profiles holding the same file names is a question about which
/// one the window should read, and this process has no basis for answering it. If the new folder is
/// already there, both are named and nothing moves.
///
/// Returns the lines worth printing, empty when there is nothing to say. It is a function taking a
/// directory rather than reading the environment itself so that the decision can be tested against
/// a temporary directory instead of against this machine's real profile.
fn adopt_webview_profile(local_app_data: Option<&std::path::Path>) -> Vec<String> {
    let Some(base) = local_app_data else {
        // No LOCALAPPDATA means this is not the Windows install the profile rule describes; there
        // is no directory here to move and no claim to make about one.
        return Vec::new();
    };
    let legacy = base.join(LEGACY_WEBVIEW_PROFILE);
    let current = base.join(WEBVIEW_PROFILE);
    if !legacy.is_dir() {
        return Vec::new();
    }
    if !current.exists() {
        return match std::fs::rename(&legacy, &current) {
            Ok(()) => vec![format!(
                "the WebView profile moved from {} to {} (the application was renamed)",
                legacy.display(),
                current.display()
            )],
            Err(error) => vec![format!(
                "the WebView profile is now {}, but moving {} failed ({error}) — the window opens \
                 with a new profile and the old one is untouched on disk",
                current.display(),
                legacy.display()
            )],
        };
    }
    vec![format!(
        "both {} and {} exist — nothing was moved, so the window reads the new one and the old \
         profile stays where it is",
        legacy.display(),
        current.display()
    )]
}

fn main() {
    // Before the builder: the WebView2 environment is created when the window is, and it reads the
    // profile folder by name. A move that happens after that point moves a folder out from under a
    // running browser process.
    let profile_notes = adopt_webview_profile(std::env::var("LOCALAPPDATA").ok().as_deref().map(std::path::Path::new));
    for note in profile_notes {
        eprintln!("maximus: {note}");
    }

    tauri::Builder::default()
        .manage(SidecarState::default())
        .manage(SessionScript::default())
        .manage(Supervision::default())
        .setup(|app| {
            // `mut` for the debug-only branch below, which adds browser arguments. A release
            // build never reassigns it, so the release compiler is told rather than the code
            // bent: a shipping binary should build without warnings to explain away.
            #[allow(unused_mut)]
            let mut builder = WebviewWindowBuilder::new(
                app,
                "main",
                WebviewUrl::App("index.html".into()),
            )
            .title("Maximus")
            .inner_size(1320.0, 840.0)
            .min_inner_size(720.0, 480.0)
            .resizable(true)
            // Re-run the injection for every document, not just the first one. The first
            // load usually happens before the backend has reported its port, so this fires
            // with nothing stored yet and does nothing; the reload case is the one it
            // exists for.
            .on_page_load(|window, payload| {
                if payload.event() != PageLoadEvent::Finished {
                    return;
                }
                // Which document the window ended up on, printed by the process that owns it.
                // A release build compiles remote debugging out, so nothing outside this
                // process can see the page — and that blind spot is how nine packaged builds
                // shipped a window showing "127.0.0.1 refused to connect" while every check
                // aimed at stdout, the port and the process tree passed. The URL carries no
                // session data; the token is injected separately, by `sidecar.rs`.
                eprintln!("maximus: window document {}", payload.url());
                let script = window
                    .try_state::<SessionScript>()
                    .and_then(|state| state.0.lock().ok().map(|guard| guard.clone()))
                    .flatten();
                if let Some(script) = script {
                    if let Err(error) = window.eval(&script) {
                        eprintln!("maximus: could not re-inject the session after a page load: {error}");
                    }
                }
            });

            #[cfg(debug_assertions)]
            if let Some(args) = browser_args() {
                eprintln!("maximus: webview devtools on 127.0.0.1 (debug build only)");
                builder = builder.additional_browser_args(&args);
            }

            let window = builder.build()?;

            // The window opens immediately; the backend arrives when it is ready.
            // Blocking here would leave a blank frame for the whole Python import.
            let handle = app.handle().clone();
            std::thread::spawn(move || supervise(handle, window));
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("could not build the Maximus shell")
        .run(|app_handle, event| {
            if let RunEvent::ExitRequested { .. } = event {
                stop(app_handle);
            }
        });
}

/// Start the backend, and start it again if it dies while the window is still open.
///
/// A backend that exits mid-session used to mean a window that sat at "backend down"
/// forever: the UI kept retrying a port nobody owned, and the only way back was to relaunch
/// the app. Now the shell notices, restarts with a bounded backoff, and re-injects the new
/// port and token — the connection layer re-reads the injected endpoint on every attempt,
/// so the page recovers without a reload.
fn supervise(handle: AppHandle, window: WebviewWindow) {
    let mut restarts: u32 = 0;
    // The three budgets the crash loop can spend besides `restarts`, each with its own
    // ceiling (ADR-151): a child that never spawned, restart requests taken by a process
    // that barely started, and deaths too healthy to be crashes.
    let mut spawn_fails: u32 = 0;
    let mut requests: u32 = 0;
    let mut slow_deaths: VecDeque<Instant> = VecDeque::new();

    loop {
        if stopping(&handle) {
            // The gap this closes: the monitor hands back an exit it noticed a moment before
            // the close began, and relaunching here would leave a backend that `stop()` never
            // had a handle on. `--watch-parent` is the backstop; this is the cheap one.
            break;
        }
        match launch(&handle, &window) {
            Launched::Closing => break,
            Launched::Failed => {
                // There is no child, so there is no uptime and no code — the fastest possible
                // failure. It used to end this supervisor outright: one transient failure
                // after a healthy two hours (an antivirus lock on the sidecar exe, a momentary
                // handle shortage) left the window open forever over a backend that would
                // never be tried again. It is now a bounded loop, and the specific spawn
                // error stays the sentence the page holds, because `launch` injects it.
                spawn_fails += 1;
                if gives_up(spawn_fails) {
                    eprintln!("maximus: the backend could not be started {spawn_fails} times in a row; giving up");
                    inject(
                        &handle,
                        &window,
                        r#"window.__MAXIMUS_ERROR__ = "the backend could not be started — see the log file in the data directory";"#,
                    );
                    break;
                }
                let delay = backoff_ms(spawn_fails);
                eprintln!(
                    "maximus: could not start the backend — retrying {spawn_fails}/{MAX_RESTARTS} in {delay} ms"
                );
                std::thread::sleep(Duration::from_millis(delay));
                continue;
            }
            Launched::Started => {
                // A child reached the slot: whatever it does next, the machine can spawn it,
                // so that budget is whole again.
                spawn_fails = 0;
            }
        }

        let Some((uptime, code)) = monitor(&handle) else {
            // Either the app is closing, or there is no child to watch. Both mean stop.
            break;
        };

        if was_requested_restart(code) {
            if uptime < FAST_REQUEST_UPTIME {
                requests += 1;
                if gives_up(requests) {
                    eprintln!("maximus: the backend asked for a restart and exited again {requests} times in a row; giving up");
                    inject(
                        &handle,
                        &window,
                        r#"window.__MAXIMUS_ERROR__ = "the settings ask this app to restart, and the restarted app asks again — see the log file in the data directory";"#,
                    );
                    break;
                }
                let delay = backoff_ms(requests);
                eprintln!(
                    "maximus: the backend asked for a restart and exited after {:.1}s — relaunching {requests}/{MAX_RESTARTS} in {delay} ms",
                    uptime.as_secs_f64()
                );
                std::thread::sleep(Duration::from_millis(delay));
                continue;
            }
            // Settings this process cannot adopt are waiting in the settings file, and only a
            // fresh launch will read them. Not a crash: no backoff, and the budgets go back to
            // zero, because a user who changes their mind twice should not spend them.
            requests = 0;
            restarts = 0;
            eprintln!("maximus: the backend exited for a restart the panel asked for — relaunching");
            continue;
        }

        if !counts_as_crash(uptime) {
            restarts = 0;
            if slow_deaths_exhaust(Instant::now(), &mut slow_deaths) {
                eprintln!(
                    "maximus: the backend has exited more than {MAX_RESTARTS} times inside {} minutes; giving up",
                    SLOW_DEATH_WINDOW.as_secs() / 60,
                );
                inject(
                    &handle,
                    &window,
                    r#"window.__MAXIMUS_ERROR__ = "the backend keeps exiting — see the log file in the data directory";"#,
                );
                break;
            }
            eprintln!(
                "maximus: the backend exited after {:.0}s — restarting immediately",
                uptime.as_secs_f64()
            );
            continue;
        }

        restarts += 1;
        if gives_up(restarts) {
            eprintln!("maximus: the backend exited {restarts} times in a row; giving up");
            inject(
                &handle,
                &window,
                r#"window.__MAXIMUS_ERROR__ = "the backend keeps exiting — see the log file in the data directory";"#,
            );
            break;
        }

        let delay = backoff_ms(restarts);
        eprintln!(
            "maximus: the backend exited after {:.1}s — restarting {restarts}/{MAX_RESTARTS} in {delay} ms",
            uptime.as_secs_f64()
        );
        std::thread::sleep(Duration::from_millis(delay));
    }
}

/// Watch the stored child until it exits, reporting how long it lived and the code it exited
/// with. `None` means "stop watching": the app is closing, or the child was taken by `stop()`.
fn monitor(handle: &AppHandle) -> Option<(Duration, Option<i32>)> {
    let started = Instant::now();
    loop {
        if stopping(handle) {
            return None;
        }
        match watch_once(handle) {
            Watched::Running => std::thread::sleep(POLL_INTERVAL),
            Watched::Exited(code) => return Some((started.elapsed(), code)),
            Watched::Absent => return None,
        }
    }
}

enum Watched {
    Running,
    /// The code the child exited with, or `None` when there was no code to read.
    Exited(Option<i32>),
    Absent,
}

fn watch_once(handle: &AppHandle) -> Watched {
    let Some(state) = handle.try_state::<SidecarState>() else {
        return Watched::Absent;
    };
    let Ok(mut guard) = state.0.lock() else {
        return Watched::Absent;
    };
    let Some(child) = guard.as_mut() else {
        return Watched::Absent;
    };
    match child.try_wait() {
        Ok(Some(status)) => {
            // Drop it here so a later `stop()` does not kill a pid the OS may already have
            // handed to another process.
            *guard = None;
            eprintln!("maximus: backend process exited ({status})");
            // `code()` is None for a process ended by a signal, which is what we want: no code
            // means no restart was asked for.
            Watched::Exited(status.code())
        }
        Ok(None) => Watched::Running,
        Err(error) => {
            eprintln!("maximus: could not check on the backend process: {error}");
            *guard = None;
            Watched::Exited(None)
        }
    }
}

fn stopping(handle: &AppHandle) -> bool {
    handle
        .try_state::<Supervision>()
        .map(|state| state.stopping.load(Ordering::SeqCst))
        .unwrap_or(true)
}

/// What one launch attempt ended with, so `supervise` can tell a child to watch from a
/// spawn that never happened and from a window that is going away. The old bare `return`
/// erased all three: a spawn failure and a closing window looked the same from the loop,
/// and `monitor` then saw an empty slot and ended the supervisor (ADR-151).
enum Launched {
    /// A child reached the slot and is watchable — even one that exited before its
    /// handshake, or was stopped for staying silent: `monitor` reads that exit, and the
    /// crash accounting bounds the retry.
    Started,
    /// Nothing was spawned. The page already holds the specific error sentence; the
    /// retry and its ceiling belong to `supervise`.
    Failed,
    /// The window began closing, or the slot itself died, mid-launch. Nothing is running;
    /// the supervisor's own stop condition is the answer.
    Closing,
}

fn launch(handle: &AppHandle, window: &WebviewWindow) -> Launched {
    let mut child = match sidecar::command().spawn() {
        Ok(child) => child,
        Err(error) => {
            eprintln!("maximus: could not start the backend process: {error}");
            inject(
                &handle,
                &window,
                &format!(
                    "window.__MAXIMUS_ERROR__ = {};",
                    serde_json::Value::String(error.to_string())
                ),
            );
            return Launched::Failed;
        }
    };

    // Backend logs must stay visible to whoever launched the shell, and must never be
    // swallowed into a pipe nobody reads (which would eventually block the backend).
    if let Some(stderr) = child.stderr.take() {
        std::thread::spawn(move || {
            for line in BufReader::new(stderr).lines().map_while(Result::ok) {
                eprintln!("backend | {line}");
            }
        });
    }
    let stdout = child.stdout.take();

    // Store the child before reading anything from it. The handshake read blocks for as
    // long as the backend takes to import, and a window closed during that window must
    // still be able to stop the process it started.
    match handle.try_state::<SidecarState>() {
        Some(state) => match state.0.lock() {
            Ok(mut guard) => {
                *guard = Some(child);
                // Checked again *after* the store, which is the half the supervisor's check
                // before the spawn cannot cover: `stop()` empties this slot to get the child,
                // so a close that began between that check and this line found an empty slot
                // and left a backend running that nothing owns. Holding the lock across the
                // check is what makes it sound — `stop()` cannot take what is still held
                // here, so the child ends up either killed below or in the slot for `stop()`
                // to kill. `--watch-parent` is the backstop; this is the cheap one.
                if stopping(handle) {
                    if let Some(mut child) = guard.take() {
                        eprintln!("maximus: the window closed while the backend was starting; stopping it");
                        let _ = child.kill();
                        let _ = child.wait();
                    }
                    return Launched::Closing;
                }
            }
            // A poisoned lock means another thread died holding the slot, and the child in it
            // is unreachable from then on. Stopping it here is the only way left that does not
            // leave a process outliving the window that started it.
            Err(_) => {
                eprintln!("maximus: the sidecar slot is poisoned; stopping the backend just started");
                let _ = child.kill();
                let _ = child.wait();
                return Launched::Closing;
            }
        },
        // Same reasoning one level up: a child with nowhere to be stored is a child that
        // nothing can ever stop.
        None => {
            eprintln!("maximus: no state handle; the backend cannot be stopped, so it is not kept");
            let _ = child.kill();
            let _ = child.wait();
            return Launched::Closing;
        }
    }

    let reading = stdout.map(|out| sidecar::read_handshake(out, HANDSHAKE_TIMEOUT));

    match reading {
        Some(sidecar::Reading::Started(handshake)) => {
            eprintln!(
                "maximus: backend {} on 127.0.0.1:{} (protocol v{})",
                handshake.version, handshake.port, handshake.protocol
            );

            // serde_json does the escaping; the token is hex, but nothing here should
            // rely on that assumption.
            let payload = serde_json::json!({
                "port": handshake.port,
                "token": handshake.token,
                "protocol": handshake.protocol,
                "version": handshake.version,
            });
            let script = format!("window.__MAXIMUS__ = {payload};");

            // Keep it for the page-load handler before injecting it, so a reload that
            // happens microseconds later still finds something to replay. This also
            // replaces the dead endpoint after a restart: a page reloaded onto a stale
            // port would otherwise never come back.
            if let Some(state) = handle.try_state::<SessionScript>() {
                if let Ok(mut guard) = state.0.lock() {
                    *guard = Some(script.clone());
                }
            }

            inject(&handle, &window, &script);
        }
        Some(sidecar::Reading::Hung) => {
            // A live child that never described itself, stopped inside its import budget.
            // The kill is what makes `monitor` see an exit — counted and bounded like any
            // other crash — and it is what releases the reader thread, whose pipe closes
            // when the child dies.
            eprintln!(
                "maximus: the backend said nothing on the handshake pipe for {:.0}s; stopping it",
                HANDSHAKE_TIMEOUT.as_secs_f64(),
            );
            inject(
                &handle,
                &window,
                r#"window.__MAXIMUS_ERROR__ = "the backend started but never reported its port";"#,
            );
            if let Some(state) = handle.try_state::<SidecarState>() {
                if let Ok(mut guard) = state.0.lock() {
                    if let Some(child) = guard.as_mut() {
                        let _ = child.kill();
                        let _ = child.wait();
                    }
                }
            }
        }
        // The pipe closed with no handshake in it — or, one level down, there was no pipe
        // at all (`sidecar::command` pipes stdout, so that half is a platform oddity).
        Some(sidecar::Reading::Exited) | None => {
            eprintln!("maximus: the backend exited before reporting its port");
            inject(
                &handle,
                &window,
                r#"window.__MAXIMUS_ERROR__ = "the backend exited before reporting its port";"#,
            );
        }
    }
    // Whatever the pipe answered, a child is in the slot (living, exited, or reaped by the
    // kill above): `monitor` will see its exit, and the budgets in `supervise` bound the
    // retry. A wedged child is no longer a free pass to respawn forever.
    Launched::Started
}

fn inject(handle: &AppHandle, window: &WebviewWindow, script: &str) {
    let window = window.clone();
    let script = script.to_string();
    if let Err(error) = handle.run_on_main_thread(move || {
        if let Err(error) = window.eval(&script) {
            eprintln!("maximus: could not inject the session into the webview: {error}");
        }
    }) {
        eprintln!("maximus: could not schedule injection: {error}");
    }
}

fn stop(app: &AppHandle) {
    // First the flag, so the supervisor knows this exit is the one it asked for. Setting
    // it after the kill would race with the monitor noticing the exit and restarting a
    // backend the app is trying to leave behind.
    if let Some(state) = app.try_state::<Supervision>() {
        state.stopping.store(true, Ordering::SeqCst);
    }

    let child = app
        .try_state::<SidecarState>()
        .and_then(|state| state.0.lock().ok().and_then(|mut guard| guard.take()));
    if let Some(mut child) = child {
        // The backend also shuts itself down on SIGINT/EOF, and watches this process for
        // the case where we cannot tell it anything; kill is the belt to those braces, and
        // wait keeps us from leaving a zombie behind.
        let _ = child.kill();
        let _ = child.wait();
    }
}

#[cfg(all(test, debug_assertions))]
mod tests {
    use super::{
        adopt_webview_profile, backoff_ms, counts_as_crash, devtools_args, gives_up,
        slow_deaths_exhaust, slow_deaths_within, was_requested_restart, FAST_REQUEST_UPTIME,
        LEGACY_WEBVIEW_PROFILE, MAX_RESTARTS, STABLE_UPTIME, WEBVIEW_PROFILE,
    };
    use std::collections::VecDeque;
    use std::time::{Duration, Instant};

    #[test]
    fn only_the_restart_the_backend_asked_for_is_treated_as_one() {
        // The whole difference between "relaunch now" and "that was crash 4 of 5".
        assert!(was_requested_restart(Some(super::RESTART_EXIT_CODE)));
        assert!(!was_requested_restart(Some(0)), "a clean exit is not a restart");
        assert!(!was_requested_restart(Some(1)), "a traceback is not a restart");
        assert!(
            !was_requested_restart(None),
            "no code to read must not be read as a restart request"
        );
    }

    #[test]
    fn the_backend_leaves_with_the_code_this_shell_relaunches_on() {
        // Two languages, one number, no shared header. If the sidecar stops returning 3 the
        // shell counts the restart as a crash and the user gets "the backend keeps exiting"
        // after five settings changes; if the shell changes its mind, the restart is a crash
        // loop. Neither should be discovered by someone clicking Restart.
        let sidecar = include_str!("../../../backend/maximus/__main__.py");
        assert!(
            sidecar.contains(&format!(
                "RESTART_EXIT_CODE = {}",
                super::RESTART_EXIT_CODE
            )),
            "backend/maximus/__main__.py no longer exits with {}, which is what this shell \
             relaunches on",
            super::RESTART_EXIT_CODE
        );
    }

    #[test]
    fn no_devtools_port_means_no_extra_switches() {
        // The shipped default: nothing added, wry's own switches left alone.
        assert!(devtools_args(None).is_none());
        assert!(devtools_args(Some("")).is_none());
        assert!(devtools_args(Some("0")).is_none());
    }

    #[test]
    fn an_asked_for_port_keeps_wrys_own_defaults() {
        // additional_browser_args replaces wry's defaults rather than appending to them,
        // so a debug run must not silently lose the smart-screen and OOUI switches.
        let args = devtools_args(Some("9223")).expect("a port was asked for");
        assert!(args.contains("--remote-debugging-port=9223"), "{args}");
        assert!(args.contains("--disable-features=msWebOOUI"), "{args}");
    }

    #[test]
    fn the_environment_cannot_smuggle_browser_arguments() {
        for junk in ["--foo=bar", "99999999", "abc", "9223 --user-data-dir=x"] {
            assert!(devtools_args(Some(junk)).is_none(), "{junk} was accepted");
        }
    }

    #[test]
    fn a_crash_loop_gives_up_instead_of_spinning_forever() {
        // A broken install that respawns forever looks like a hung app from outside and
        // fills the log file from inside. The bound is what turns it into an error message.
        assert!(!gives_up(1));
        assert!(!gives_up(MAX_RESTARTS));
        assert!(gives_up(MAX_RESTARTS + 1));
    }

    #[test]
    fn the_restart_backoff_grows_and_stays_bounded() {
        let delays: Vec<u64> = (1..=12).map(backoff_ms).collect();
        for pair in delays.windows(2) {
            assert!(pair[1] >= pair[0], "{delays:?} must not shrink");
        }
        assert!(delays.iter().all(|d| *d <= 8_000), "{delays:?} is unbounded");
        // Faster than the monitor's own poll interval and the loop would re-detect the
        // same exit before the OS had finished reporting it.
        assert!(backoff_ms(1) >= 250, "{delays:?} starts below the poll interval");
    }

    #[test]
    fn a_long_healthy_run_is_not_counted_as_another_crash() {
        assert!(counts_as_crash(Duration::from_secs(0)));
        assert!(counts_as_crash(STABLE_UPTIME - Duration::from_millis(1)));
        assert!(!counts_as_crash(STABLE_UPTIME));
        assert!(!counts_as_crash(Duration::from_secs(3_600)));
    }

    #[test]
    fn too_many_slow_deaths_in_one_window_give_up_and_old_ones_stop_counting() {
        // The disguise this closes (ADR-151): a child dying every minute is "stable" to
        // `counts_as_crash` forever, and the crash budget was reset by the same uptime that
        // killed it — the unbounded respawn `MAX_RESTARTS` exists to prevent, wearing
        // STABLE_UPTIME's disguise. The arithmetic walk below is the whole contract: deaths
        // age out of the window, and the death past the budget is the one that answers true.
        let t = Instant::now();
        let at = |secs: u64| t.checked_add(Duration::from_secs(secs)).expect("relative to now");
        let window = Duration::from_secs(60);
        let mut deaths: VecDeque<Instant> = VecDeque::new();

        assert!(!slow_deaths_within(at(0), window, 5, &mut deaths));
        assert!(!slow_deaths_within(at(10), window, 5, &mut deaths));
        // at(65): at(0) is 65 s old and falls out; at(10) is 55 s old and stays. The window
        // prunes; it does not merely count.
        assert!(!slow_deaths_within(at(65), window, 5, &mut deaths));
        assert!(!slow_deaths_within(at(70), window, 5, &mut deaths));
        // at(75): at(10) has aged out too — the live set is now 65, 70, 75.
        assert!(!slow_deaths_within(at(75), window, 5, &mut deaths));
        assert!(!slow_deaths_within(at(80), window, 5, &mut deaths));
        // Five inside the window is exactly the budget, and a budget that exactly full is
        // not yet spent — the same edge `gives_up` draws for crashes.
        assert!(!slow_deaths_within(at(85), window, 5, &mut deaths));
        // The sixth inside the window is the give-up.
        assert!(slow_deaths_within(at(90), window, 5, &mut deaths));
    }

    #[test]
    fn the_real_window_and_the_crash_budget_are_the_ones_the_loop_uses() {
        // The wrapper is where the constants get wired; six deaths stamped *now* are all
        // inside fifteen real minutes by construction, so the seventh record is what
        // crosses `MAX_RESTARTS`.
        let now = Instant::now();
        let mut deaths: VecDeque<Instant> = VecDeque::new();
        for _ in 0..MAX_RESTARTS {
            assert!(!slow_deaths_exhaust(now, &mut deaths));
        }
        assert!(slow_deaths_exhaust(now, &mut deaths));
    }

    #[test]
    fn a_restart_request_faster_than_the_crash_pardon_gets_its_own_budget() {
        // If this threshold ever crossed `STABLE_UPTIME`, every fast request would exit
        // through the crash branch first and the request budget would be dead code by
        // construction — so the ordering is what the test pins, not the numbers.
        assert!(FAST_REQUEST_UPTIME < STABLE_UPTIME);
    }

    /// A scratch stand-in for `%LOCALAPPDATA%`, unique per test.
    fn scratch_local_app_data(label: &str) -> std::path::PathBuf {
        let path = std::env::temp_dir().join(format!(
            "maximus-profile-{}-{}",
            label,
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(&path).expect("a scratch directory");
        path
    }

    #[test]
    fn a_profile_left_by_the_old_name_is_moved_before_the_window_opens() {
        let base = scratch_local_app_data("move");
        let legacy = base.join(LEGACY_WEBVIEW_PROFILE);
        std::fs::create_dir_all(legacy.join("EBWebView")).unwrap();
        std::fs::write(legacy.join("EBWebView").join("Preferences"), br#"{"zoom":1.25}"#).unwrap();

        let notes = adopt_webview_profile(Some(&base));
        assert_eq!(notes.len(), 1, "{notes:?}");
        assert!(notes[0].contains("moved"), "{}", notes[0]);
        assert!(!legacy.exists(), "the old profile folder is still there");
        let moved = base
            .join(WEBVIEW_PROFILE)
            .join("EBWebView")
            .join("Preferences");
        assert_eq!(
            std::fs::read(&moved).unwrap(),
            br#"{"zoom":1.25}"#,
            "the profile did not arrive intact"
        );
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn a_profile_is_never_merged_into_one_that_already_exists() {
        // Two profiles is a question about which one the window should read. This process does not
        // know the answer, so it says so and touches neither.
        let base = scratch_local_app_data("both");
        let legacy = base.join(LEGACY_WEBVIEW_PROFILE);
        let current = base.join(WEBVIEW_PROFILE);
        std::fs::create_dir_all(legacy.join("EBWebView")).unwrap();
        std::fs::create_dir_all(current.join("EBWebView")).unwrap();
        std::fs::write(legacy.join("EBWebView").join("Preferences"), b"old").unwrap();
        std::fs::write(current.join("EBWebView").join("Preferences"), b"new").unwrap();

        let notes = adopt_webview_profile(Some(&base));
        assert_eq!(notes.len(), 1, "{notes:?}");
        assert!(
            notes[0].contains("nothing was moved"),
            "{}",
            notes[0]
        );
        assert_eq!(
            std::fs::read(legacy.join("EBWebView").join("Preferences")).unwrap(),
            b"old",
            "the old profile was overwritten"
        );
        assert_eq!(
            std::fs::read(current.join("EBWebView").join("Preferences")).unwrap(),
            b"new",
            "the current profile was overwritten"
        );
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn nothing_to_say_when_there_is_no_old_profile() {
        // The common case on a fresh install, and on a machine where LOCALAPPDATA is not set: no
        // move, and no line in the log claiming one happened.
        assert!(adopt_webview_profile(None).is_empty());
        let base = scratch_local_app_data("empty");
        assert!(adopt_webview_profile(Some(&base)).is_empty());
        assert!(!base.join(WEBVIEW_PROFILE).exists(), "a profile was created");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn the_profile_name_is_the_identifier_the_bundle_declares() {
        // WebView2 derives the folder from the bundle identifier, so the constant here and the
        // identifier in the config are one value written in two files. A rename of either alone
        // moves the window's profile to a folder this code will not migrate.
        let config = include_str!("../tauri.conf.json");
        assert!(
            config.contains(&format!("\"identifier\": \"{WEBVIEW_PROFILE}\"")),
            "tauri.conf.json no longer declares {WEBVIEW_PROFILE}"
        );
    }
}
