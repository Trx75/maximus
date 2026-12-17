//! Starting the Python backend and reading its handshake.
//!
//! The shell never learns a fixed port: the backend binds an ephemeral loopback socket
//! and reports `{port, token}` on stdout. That line is the only channel for the token,
//! which is why stdout is parsed here and the token is then injected into the WebView as
//! a script rather than as a URL query (docs/ARCHITECTURE.md, "Process lifecycle").

use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// A compiled sidecar next to the executable wins; otherwise run the repo's venv.
pub fn command() -> Command {
    let mut cmd = match (packaged_binary(), venv_python()) {
        (Some(path), _) => {
            let mut cmd = Command::new(&path);
            cmd.args(["serve", "--port", "0"]);
            cmd
        }
        // The venv interpreter directly, not `uv run`. On Windows killing a wrapper does
        // not kill its child: `uv run` would leave a python.exe holding the loopback port
        // and the session token after the window closed. Measured — an orphan survived
        // `child.kill()` during M1 validation.
        (None, Some(python)) => {
            let mut cmd = Command::new(python);
            cmd.args(["-m", "maximus", "serve", "--port", "0"]);
            // `venv_python()` only answers when the checkout is here, so this cannot name a
            // directory on another machine.
            if let Some(dir) = checkout_backend() {
                cmd.current_dir(dir);
            }
            cmd
        }
        (None, None) => {
            // No compiled sidecar and no venv. In a checkout that means nobody has run `uv sync`
            // yet, and `uv run` is the right answer. In a bundle it means the bundle is missing its
            // backend, and there is nothing here to run: the command still fails, but it fails in
            // the folder this shell is standing in rather than in a directory on the machine that
            // built it, and the window is told which.
            let mut cmd = Command::new("uv");
            cmd.args(["run", "maximus", "serve", "--port", "0"]);
            if let Some(dir) = checkout_backend() {
                cmd.current_dir(dir);
            }
            cmd
        }
    };

    // The backend watches this process and shuts itself down if it disappears. The shell
    // can be closed politely, and then `stop()` below kills the child; it can also be
    // killed, and then nothing here runs at all. Measured 2026-10-13: `Stop-Process
    // -Force` on maximus.exe left two backends listening, each holding a loopback port and
    // a live token. The child cannot be trusted to be told, so it is told in advance.
    cmd.args(["--watch-parent", &std::process::id().to_string()]);

    // A dev WebView loads Vite's devUrl, so the page's origin is the dev server's and the
    // backend must be told to admit it (ADR-014). Packaged builds come from Tauri's custom
    // protocol, which the backend allows by default. Read it from tauri.conf.json rather
    // than restating it: the dev port moved once during M1 validation and a mismatch here
    // would surface only as a dead link in the UI.
    #[cfg(debug_assertions)]
    if let Some(origin) = dev_origin() {
        cmd.args(["--allow-origin", &origin]);
    }

    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    cmd
}

/// The origin the WebView will report in a development build, taken from `build.devUrl`.
///
/// Debug-only: a packaged build loads Tauri's own protocol and the backend admits that by
/// default, so nothing in a release binary reads this — and the release build says so rather
/// than carrying a dead function into the shipped exe.
#[cfg(any(debug_assertions, test))]
fn dev_origin() -> Option<String> {
    let conf: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json")).ok()?;
    let url = conf.pointer("/build/devUrl")?.as_str()?;
    Some(url.trim_end_matches('/').to_string())
}

/// Where a compiled sidecar may live, most preferred first.
///
/// Two layouts, because there are two ways to install one. A directory the user carries — and a
/// development checkout — puts the executable itself beside the shell. A Tauri bundle installs the
/// onedir PyInstaller output as a `bundle.resources` entry, and on Windows that lands in the
/// executable's own folder: `tauri-utils`' `resource_dir_from` returns the exe directory for
/// Windows unconditionally ("Windows also includes the resources in the executable folder"), so a
/// resource targeted at `maximus-backend` arrives as `<exe dir>\maximus-backend\`. It has to be a
/// resource rather than an `externalBin` because onedir is a folder, not a file.
///
/// The name is not free. It is the `name=` of `backend/packaging/maximus-backend.spec`, and a
/// test below reads that recipe to pin the coupling — a sidecar built under another name would
/// be silently ignored at runtime, and the shell would fall back to a venv the packaged machine
/// does not have.
fn sidecar_candidates(exe_dir: &Path) -> Vec<PathBuf> {
    vec![
        exe_dir.join("maximus-backend.exe"),
        exe_dir.join("maximus-backend").join("maximus-backend.exe"),
    ]
}

fn packaged_binary() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    sidecar_candidates(exe.parent()?)
        .into_iter()
        .find(|candidate| candidate.exists())
}

/// The project venv's interpreter, if one has been created.
fn venv_python() -> Option<PathBuf> {
    let venv = checkout_backend()?.join(".venv");
    let candidate = if cfg!(windows) {
        venv.join("Scripts").join("python.exe")
    } else {
        venv.join("bin").join("python")
    };
    candidate.exists().then_some(candidate)
}

/// The repository's `backend` directory — when this shell was built from a checkout that is still
/// where it was built.
///
/// `CARGO_MANIFEST_DIR` is the build machine's absolute path, compiled into the binary. For the
/// shell a developer runs out of this checkout that is exactly the right answer. For the shell in
/// `dist\portable\Maximus` it is a fact about a computer that is not the one running it: a shipped
/// executable carrying that string says where somebody else's files were, and the two development
/// fallbacks below would then look for a venv on a machine that has no repository at all. So the
/// path is asked whether it exists before it is used, and `None` means "this is a bundle, not a
/// checkout" — which is the same distinction `packaged_binary()` above is making.
fn checkout_backend() -> Option<PathBuf> {
    // app/src-tauri -> repository root -> backend
    let dir = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
        .join("backend");
    dir.exists().then_some(dir)
}

#[derive(Debug)]
pub struct Handshake {
    pub port: u16,
    pub token: String,
    pub protocol: u64,
    pub version: String,
}

/// What the handshake pipe answered with — the three outcomes the supervisor treats
/// differently: a session to inject, a child that died before describing itself, and a child
/// that is alive and saying nothing. The third is what the old `Option` swallowed: a process
/// wedged before its first line looks exactly like "nothing parseable arrived", and waiting
/// for it parked the supervisor for the rest of the window's life.
#[derive(Debug)]
pub enum Reading {
    Started(Handshake),
    Exited,
    Hung,
}

/// How many pre-handshake lines the reader may skip before giving up on the pipe. 512, not
/// the 64 it used to be: a launcher that prints a real traceback to stdout before a *later*
/// attempt answers with the handshake used to end the read at line 65, and the skip is now
/// cheap anyway because each skipped line is echoed rather than swallowed.
const MAX_SKIPPED_LINES: usize = 512;

/// Read the single handshake line, skipping anything the toolchain prints first, and answer
/// within `timeout` no matter what the pipe does.
///
/// The wait has to be bounded two ways, because the pipe can go on forever in two ways. The
/// line ceiling is the loud one — a chatty launcher cannot push the handshake past
/// `MAX_SKIPPED_LINES`. The timeout is the quiet one — a child that opens the pipe and then
/// stays silent (wedged in an import, waiting on a console prompt) never closes it, and
/// `read_line` would park here for as long as that child lives. The caller decides what a
/// hang is worth; this function only promises to answer by the deadline.
///
/// Lines skipped for want of a `{` are echoed to the shell's stderr rather than swallowed:
/// a traceback the backend printed to *stdout* was otherwise invisible, and "exited before
/// reporting its port" with no trace of why was the one failure this shell read blind. A
/// JSON-shaped line that will not parse is the exception — that is protocol noise on the
/// handshake pipe, and the outcome already names it.
pub fn read_handshake<R: Read + Send + 'static>(reader: R, timeout: Duration) -> Reading {
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || tx.send(read_lines(reader)).ok());
    match rx.recv_timeout(timeout) {
        Ok(Some(handshake)) => Reading::Started(handshake),
        Ok(None) => Reading::Exited,
        // The reader thread died without answering; the pipe it owned closed with it.
        Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => Reading::Exited,
        Err(std::sync::mpsc::RecvTimeoutError::Timeout) => Reading::Hung,
    }
}

fn read_lines<R: Read>(reader: R) -> Option<Handshake> {
    let mut reader = BufReader::new(reader);
    let mut line = String::new();
    for _ in 0..MAX_SKIPPED_LINES {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => return None,
            Ok(_) => {}
        }
        let trimmed = line.trim();
        if trimmed.starts_with('{') {
            if let Some(handshake) = parse(trimmed) {
                return Some(handshake);
            }
        } else if !trimmed.is_empty() {
            eprintln!("backend | {trimmed}");
        }
    }
    None
}

fn parse(line: &str) -> Option<Handshake> {
    let value: serde_json::Value = serde_json::from_str(line).ok()?;
    let port = value.get("port")?.as_u64()?;
    let token = value.get("token")?.as_str()?;
    if port == 0 || port > u16::MAX as u64 || token.len() < 32 {
        return None;
    }
    Some(Handshake {
        port: port as u16,
        token: token.to_string(),
        protocol: value
            .get("protocol")
            .and_then(serde_json::Value::as_u64)
            .unwrap_or(0),
        version: value
            .get("version")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("unknown")
            .to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::{
        command, dev_origin, parse, read_handshake, sidecar_candidates, venv_python,
        Handshake, Reading, MAX_SKIPPED_LINES,
    };
    use std::io::Cursor;
    use std::time::Duration;

    const JSON: &str =
        "{\"port\": 43100, \"token\": \"012345678901234567890123456789abcd\", \"protocol\": 2, \"version\": \"0.2.0\"}";

    #[test]
    fn the_handshake_is_still_found_behind_the_banner_a_launcher_prints() {
        let pipe = Cursor::new(format!("importing things\nloading weights\n{JSON}\n").into_bytes());
        match read_handshake(pipe, Duration::from_secs(5)) {
            Reading::Started(handshake) => {
                assert_eq!(handshake.port, 43100);
                assert_eq!(handshake.version, "0.2.0");
            }
            other => panic!("expected a session, got {other:?}"),
        }
    }

    #[test]
    fn a_pipe_that_stays_silent_is_a_hang_and_not_an_exit() {
        // The defect this split pays for: `read_line` on a live silent pipe never returns,
        // and the old code had no clock on it. A reader that never yields one byte must
        // come back as `Hung` by the deadline, not as "nothing parseable arrived".
        // (The spawned reader thread parks here until the test binary exits; harmless.)
        struct NeverReader;
        impl std::io::Read for NeverReader {
            fn read(&mut self, _buf: &mut [u8]) -> std::io::Result<usize> {
                loop {
                    std::thread::sleep(Duration::from_millis(50));
                }
            }
        }
        let started = std::time::Instant::now();
        assert!(matches!(
            read_handshake(NeverReader, Duration::from_millis(80)),
            Reading::Hung
        ));
        assert!(
            started.elapsed() < Duration::from_secs(2),
            "the wait ended on the pipe's schedule, not the deadline's"
        );
    }

    #[test]
    fn a_pipe_that_closes_with_nothing_to_say_is_an_exit() {
        let noisy = Cursor::new(b"just a banner\n".to_vec());
        assert!(matches!(
            read_handshake(noisy, Duration::from_secs(5)),
            Reading::Exited
        ));
        let empty = Cursor::new(Vec::<u8>::new());
        assert!(matches!(
            read_handshake(empty, Duration::from_secs(5)),
            Reading::Exited
        ));
    }

    #[test]
    fn the_skip_ceiling_holds_a_whole_traceback_and_the_answer_after_it() {
        // The old ceiling of 64 lines ended the read on line 65 — a launcher that prints a
        // long traceback before a *later* attempt's handshake lost the handshake. A noise
        // run just under the ceiling plus the answer must still read as a session.
        let mut noise = String::new();
        for i in 0..MAX_SKIPPED_LINES - 1 {
            noise.push_str(&format!("noise line {i}\n"));
        }
        noise.push_str(JSON);
        noise.push('\n');
        assert!(matches!(
            read_handshake(Cursor::new(noise.into_bytes()), Duration::from_secs(5)),
            Reading::Started(Handshake { port: 43100, .. })
        ));
    }

    #[test]
    fn a_pipe_of_pure_noise_stops_being_read_at_the_ceiling() {
        // The ceiling still exists, and still bites: past it the pipe is given up on rather
        // than read forever. The answer has to sit *behind* the ceiling for the case to say
        // anything — an earlier version of this test fed the pipe pure noise and asserted
        // `Exited`, and it was no control at all: a `Cursor` ends in EOF, EOF reads as
        // `Exited` too, and raising the ceiling to a million left it green. With the
        // handshake past the ceiling, removing the ceiling turns this red: the read would
        // reach the JSON line and report a session the shell had given up on.
        let noise = "chatter\n".repeat(MAX_SKIPPED_LINES + 10);
        let beyond = noise + JSON + "\n";
        assert!(matches!(
            read_handshake(Cursor::new(beyond.into_bytes()), Duration::from_secs(5)),
            Reading::Exited
        ));
    }

    #[test]
    fn the_dev_origin_is_the_dev_url() {
        // The backend refuses an origin it was never told about, so if this drifts away
        // from vite.config.ts the UI shows a dead link and nothing else.
        let origin = dev_origin().expect("tauri.conf.json declares build.devUrl");
        assert!(
            origin.starts_with("http://127.0.0.1:"),
            "{origin} is not a loopback dev origin"
        );
        assert!(!origin.ends_with('/'), "{origin} must not carry a trailing slash");
    }

    #[cfg(debug_assertions)]
    #[test]
    fn a_debug_build_names_the_origin_the_backend_must_admit() {
        let args: Vec<String> = command()
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        let at = args
            .iter()
            .position(|a| a == "--allow-origin")
            .expect("a dev build must tell the backend which origin to admit");
        assert_eq!(args[at + 1], dev_origin().unwrap());
    }

    #[test]
    fn the_venv_interpreter_is_preferred_over_a_wrapper() {
        // Shutdown correctness, not tidiness: `uv run` is a wrapper, and on Windows
        // killing it does not kill the python child underneath it.
        let Some(python) = venv_python() else {
            return; // no venv on this machine — the uv fallback is the correct choice
        };
        let checkout = super::checkout_backend().expect("a venv implies a checkout this test can name");
        assert!(
            python.starts_with(checkout.join(".venv")),
            "{python:?} is not inside backend/.venv"
        );
        assert_eq!(
            command().get_program(),
            python.as_os_str(),
            "the shell must spawn the backend itself, so killing the shell kills the backend"
        );
    }

    #[test]
    fn a_sidecar_built_next_to_the_shell_wins_over_the_bundled_folder() {
        // Both layouts are searched, and the order matters: a directory that has a stale bundled
        // folder and a fresh executable beside the shell must run the fresh one.
        let candidates = sidecar_candidates(std::path::Path::new("/install"));
        assert_eq!(
            candidates[0],
            std::path::PathBuf::from("/install/maximus-backend.exe")
        );
        assert!(candidates.len() > 1, "the bundle layout must be a candidate too");
        let bundled = std::path::Path::new("/install/maximus-backend/maximus-backend.exe");
        assert!(
            candidates.iter().any(|c| c == bundled),
            "{candidates:?} does not include where a Windows bundle installs its resources"
        );
    }

    #[test]
    fn the_recipe_builds_the_name_this_shell_looks_for() {
        // The coupling between two languages, pinned where a rename in either one breaks a
        // test rather than shipping a build that silently runs without a backend.
        let recipe = include_str!("../../../backend/packaging/maximus-backend.spec");
        assert!(
            recipe.contains("name=\"maximus-backend\""),
            "the PyInstaller recipe no longer produces `maximus-backend`, which is the name \
             sidecar.rs looks for beside the executable"
        );
        assert!(
            recipe.contains("console=True"),
            "a windowed sidecar cannot write the handshake line the token travels on"
        );
        assert!(
            recipe.contains("maximus/voice/hosts"),
            "the recipe must carry the PowerShell hosts: hostproc.py resolves them next to \
             its own module, and a frozen build without them fails only when the microphone \
             is pressed"
        );
    }

    #[test]
    fn the_bundle_overlay_installs_the_sidecar_where_this_shell_looks() {
        // `bundle.resources` is a map of source -> target, and on Windows the target is relative
        // to the executable's own folder. If that target stops matching the second candidate
        // above, the installer builds cleanly and the installed app finds no backend at all.
        let overlay: serde_json::Value =
            serde_json::from_str(include_str!("../tauri.bundle.json")).expect("invalid JSON");
        let resources = overlay
            .pointer("/bundle/resources")
            .and_then(serde_json::Value::as_object)
            .expect("the overlay declares bundle.resources as a source -> target map");

        let source = resources
            .iter()
            .find(|(_, target)| target.as_str() == Some("maximus-backend"))
            .map(|(source, _)| source.clone())
            .expect("the overlay must install the sidecar folder as `maximus-backend`");
        assert!(
            source.ends_with("/sidecar-dir/maximus-backend"),
            "{source} is not the onedir output of backend/packaging/maximus-backend.spec"
        );

        let bundled = sidecar_candidates(std::path::Path::new("/install"))
            .into_iter()
            .find(|c| c.parent() != Some(std::path::Path::new("/install")))
            .expect("the bundle layout must be a candidate");
        assert_eq!(
            bundled
                .parent()
                .and_then(|p| p.file_name())
                .map(|s| s.to_string_lossy().into_owned()),
            Some("maximus-backend".to_string()),
            "the overlay installs the sidecar into a folder this shell never searches"
        );

        // The notices file travels too: an MIT/BSD/ISC tree cannot be shipped with only a table.
        assert!(
            resources
                .values()
                .any(|t| t.as_str() == Some("THIRD-PARTY-NOTICES.md")),
            "the licence texts must be bundled next to the executable"
        );
    }

    #[test]
    fn the_base_config_builds_without_anything_from_dist() {
        // `tauri::generate_context!` resolves `bundle.resources` at *compile* time and fails the
        // build when a path is missing. `dist/` is gitignored and produced by scripts/package.ps1,
        // so a resource path in this file would break `cargo test` in a fresh checkout — which is
        // how the shipping bits ended up in the overlay instead.
        let conf: serde_json::Value =
            serde_json::from_str(include_str!("../tauri.conf.json")).expect("invalid JSON");
        assert!(
            conf.pointer("/bundle/resources").is_none(),
            "a bundle.resources entry in tauri.conf.json makes the test tier depend on a build"
        );
        assert_eq!(
            conf.pointer("/bundle/active").and_then(serde_json::Value::as_bool),
            Some(false),
            "bundling is switched on by tauri.bundle.json, merged with `--config` at build time"
        );
    }

    #[test]
    fn the_shell_tells_the_backend_which_process_to_watch() {
        // The one defence against an orphan that survives a killed shell: the child knows
        // whose death means it should stop. Passing the wrong pid — or none — leaves a
        // backend listening with a live token and nobody to answer for it.
        let args: Vec<String> = command()
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        let at = args
            .iter()
            .position(|a| a == "--watch-parent")
            .expect("the shell must name the pid the backend should watch");
        assert_eq!(args[at + 1], std::process::id().to_string());
    }

    fn handshake(port: u64, token: &str) -> String {
        format!(
            r#"{{"port": {port}, "token": "{token}", "version": "0.1.0", "protocol": 1, "bind_host": "127.0.0.1"}}"#
        )
    }

    const TOKEN: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    #[test]
    fn accepts_a_well_formed_handshake() {
        let parsed = parse(&handshake(54_321, TOKEN)).expect("should parse");
        assert_eq!(parsed.port, 54_321);
        assert_eq!(parsed.token, TOKEN);
        assert_eq!(parsed.protocol, 1);
        assert_eq!(parsed.version, "0.1.0");
    }

    #[test]
    fn rejects_a_zero_port() {
        assert!(parse(&handshake(0, TOKEN)).is_none());
    }

    #[test]
    fn rejects_a_port_out_of_range() {
        assert!(parse(&handshake(99_999_999, TOKEN)).is_none());
    }

    #[test]
    fn rejects_a_short_token() {
        assert!(parse(&handshake(1234, "too-short")).is_none());
    }

    #[test]
    fn rejects_a_missing_token_entirely() {
        assert!(parse(r#"{"port": 1234}"#).is_none());
    }

    #[test]
    fn ignores_unrelated_launcher_output() {
        assert!(parse("Resolving dependencies...").is_none());
        assert!(parse("").is_none());
        assert!(parse("{ not json").is_none());
    }
}
