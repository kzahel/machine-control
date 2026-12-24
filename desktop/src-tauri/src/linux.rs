use serde_json::{json, Value};
use std::{
    ffi::OsString,
    io::{BufRead, BufReader, Read, Write},
    os::fd::AsRawFd,
    os::unix::{net::UnixStream, process::CommandExt},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc, Mutex, OnceLock,
    },
    time::Duration,
};
use tauri::Manager;

static EPOCH: AtomicU64 = AtomicU64::new(0);
static GENERATION: Mutex<Option<String>> = Mutex::new(None);

pub fn epoch() -> u64 {
    EPOCH.load(Ordering::Acquire)
}

static RUNTIME: Mutex<Option<Runtime>> = Mutex::new(None);
static APP: OnceLock<tauri::AppHandle> = OnceLock::new();
static EXITING: AtomicBool = AtomicBool::new(false);
static RECOVERING: AtomicBool = AtomicBool::new(false);

struct Runtime {
    child: Child,
    input: Option<ChildStdin>,
    replies: mpsc::Receiver<Result<Value, String>>,
}

/// Startup includes the policy process's own 15-second handshake. Ordinary
/// calls outlast the resident's 5-second policy calls, so a slow policy is
/// reported by the resident instead of ending it. Missing the deadline still
/// ends the companion: a late reply must never answer a later command.
fn deadline(command: &Value) -> Duration {
    if command["method"] == "hello" {
        Duration::from_secs(30)
    } else {
        Duration::from_secs(15)
    }
}

impl Runtime {
    fn call(&mut self, command: &Value) -> Result<Value, String> {
        self.call_within(command, deadline(command))
    }

    fn call_within(&mut self, command: &Value, deadline: Duration) -> Result<Value, String> {
        if self.child.try_wait().map_err(|e| e.to_string())?.is_some() {
            crate::diagnostics::record("companion.exited");
            return Err("Resident stopped; restarting it".into());
        }
        let bytes = serde_json::to_vec(command).map_err(|e| e.to_string())?;
        if bytes.len() > 65536 {
            return Err("Operator command is too large".into());
        }
        let input = self.input.as_mut().ok_or("Resident input closed")?;
        input.write_all(&bytes).map_err(|e| e.to_string())?;
        input.write_all(b"\n").map_err(|e| e.to_string())?;
        input.flush().map_err(|e| e.to_string())?;
        self.replies
            .recv_timeout(deadline)
            .map_err(|error| match error {
                mpsc::RecvTimeoutError::Timeout => {
                    crate::diagnostics::record("companion.timeout");
                    "Resident did not respond; restarting it".to_owned()
                }
                mpsc::RecvTimeoutError::Disconnected => {
                    crate::diagnostics::record("companion.exited");
                    "Resident closed its operator channel; restarting it".to_owned()
                }
            })?
    }
}

impl Drop for Runtime {
    fn drop(&mut self) {
        // Closing input lets a responsive resident remove its sockets and
        // revoke access itself before the kill.
        drop(self.input.take());
        for _ in 0..100 {
            if self.child.try_wait().ok().flatten().is_some() {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

pub fn instance() -> String {
    let args: Vec<String> = std::env::args().collect();
    args.iter()
        .position(|arg| arg == "--instance")
        .and_then(|index| args.get(index + 1))
        .cloned()
        .unwrap_or_else(|| "desktop".into())
}

pub fn cli(args: &[OsString]) -> Option<i32> {
    if args.first().is_none_or(|arg| arg != "presentation") {
        return None;
    }
    let context: tauri::Context<tauri::Wry> = tauri::generate_context!();
    let result =
        tauri::utils::platform::resource_dir(context.package_info(), &tauri::Env::default())
            .map_err(|error| error.to_string())
            .and_then(|directory| {
                let mut command = Command::new("/usr/bin/python3");
                sanitize_system_command(&mut command)?;
                command
                    .args(["-I", "-B"])
                    .arg(directory.join("linux-runtime/presentation.py"))
                    .args(&args[1..])
                    .status()
                    .map_err(|error| error.to_string())
            });
    Some(match result {
        Ok(status) => status.code().unwrap_or(1),
        Err(error) => {
            eprintln!("{error}");
            1
        }
    })
}

pub fn sanitize_system_command(command: &mut Command) -> Result<(), String> {
    // AppImage libraries belong to the Tauri process. The system Python/GI
    // companion uses the installed desktop libraries and typelibs instead.
    for name in [
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
        "LD_AUDIT",
        "GI_TYPELIB_PATH",
        "GST_PLUGIN_PATH",
        "GST_PLUGIN_SYSTEM_PATH",
        "GST_PLUGIN_SYSTEM_PATH_1_0",
        "GST_PLUGIN_PATH_1_0",
        "GST_PLUGIN_SCANNER",
        "GST_REGISTRY",
        "GSTREAMER_PREFIX",
        "GTK_PATH",
        "GTK_MODULES",
        "GTK_DATA_PREFIX",
        "GTK_EXE_PREFIX",
        "GSETTINGS_SCHEMA_DIR",
        "GDK_BACKEND",
        "GTK_IM_MODULE_FILE",
        "GIO_MODULE_DIR",
        "GIO_EXTRA_MODULES",
        "GDK_PIXBUF_MODULE_FILE",
        "GDK_PIXBUF_MODULEDIR",
        "APPDIR",
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONUSERBASE",
        "PYTHONPLATLIBDIR",
        "PYTHONINSPECT",
        "PYTHONSTARTUP",
    ] {
        command.env_remove(name);
    }
    if let Some(appdir) = std::env::var_os("APPDIR") {
        // Keep the user's ordinary data search paths, excluding this mounted
        // bundle's GTK/GIO data. The companion uses the system desktop stack.
        if let Some(paths) = std::env::var_os("XDG_DATA_DIRS") {
            let kept: Vec<_> = std::env::split_paths(&paths)
                .filter(|path| !path.starts_with(&appdir))
                .collect();
            command.env(
                "XDG_DATA_DIRS",
                std::env::join_paths(kept).map_err(|e| e.to_string())?,
            );
        }
    }
    Ok(())
}

pub fn start(app: &tauri::AppHandle) -> Result<(), String> {
    APP.set(app.clone())
        .map_err(|_| "Operator already initialized")?;
    spawn(app)
}

/// The resident was lost: restart it with backoff, then turn its access
/// back on unless a person acted since it was last observed.
pub fn recover() {
    if EXITING.load(Ordering::Acquire) || RECOVERING.swap(true, Ordering::AcqRel) {
        return;
    }
    let Some(app) = APP.get().cloned() else {
        RECOVERING.store(false, Ordering::Release);
        return;
    };
    let mut plan = crate::recovery::plan(&app.package_info().version.to_string());
    std::thread::spawn(move || {
        loop {
            std::thread::sleep(crate::recovery::backoff());
            if EXITING.load(Ordering::Acquire) {
                break;
            }
            match spawn(&app) {
                Ok(()) => {
                    crate::recovery::resident_started();
                    crate::state_poll::changed();
                    crate::diagnostics::record("resident.restarted");
                    if let Some(plan) = plan.take() {
                        crate::recovery::restore(app.clone(), plan);
                    }
                    break;
                }
                Err(_) => crate::diagnostics::record("resident.restart_failed"),
            }
        }
        RECOVERING.store(false, Ordering::Release);
    });
}

fn spawn(app: &tauri::AppHandle) -> Result<(), String> {
    if EXITING.load(Ordering::Acquire) {
        return Err("Operator exiting".into());
    }
    let directory = app
        .path()
        .resource_dir()
        .map_err(|e| e.to_string())?
        .join("linux-runtime");
    let parent = std::process::id();
    let mut command = Command::new("/usr/bin/python3");
    command
        .args(["-I", "-B"])
        .arg(directory.join("desktop.py"))
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    sanitize_system_command(&mut command)?;
    // The kernel ends this exact child if its operator dies. Pipe EOF also
    // closes the portal and revokes access; no PID file grants kill authority.
    unsafe {
        command.pre_exec(move || {
            if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            if libc::getppid() as u32 != parent {
                return Err(std::io::Error::other("Operator exited during spawn"));
            }
            Ok(())
        });
    }
    let mut child = command.spawn().map_err(|e| e.to_string())?;
    if let Some(stderr) = child.stderr.take() {
        crate::diagnostics::drain(stderr);
    }
    let input = child.stdin.take().ok_or("Resident input missing")?;
    // Fail and reap on a full companion pipe; never block a worker indefinitely.
    unsafe {
        let flags = libc::fcntl(input.as_raw_fd(), libc::F_GETFL);
        if flags < 0 || libc::fcntl(input.as_raw_fd(), libc::F_SETFL, flags | libc::O_NONBLOCK) < 0
        {
            let _ = child.kill();
            let _ = child.wait();
            return Err("Companion pipe setup failed".into());
        }
    }
    let output = child.stdout.take().ok_or("Resident output missing")?;
    let (send, replies) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut reader = BufReader::new(output);
        loop {
            let mut frame = Vec::new();
            let mut bounded = reader.by_ref().take(1024 * 1024 + 1);
            let result = bounded.read_until(b'\n', &mut frame);
            if matches!(result, Ok(0)) {
                break;
            }
            let value = result.map_err(|e| e.to_string()).and_then(|_| {
                if frame.len() > 1024 * 1024 || frame.last() != Some(&b'\n') {
                    return Err("Resident reply too large".into());
                }
                serde_json::from_slice(&frame).map_err(|e| e.to_string())
            });
            // Not a reply: the resident became active, so read its state.
            if value.as_ref().is_ok_and(changed) {
                crate::state_poll::changed();
                continue;
            }
            let failed = value.is_err();
            if send.send(value).is_err() || failed {
                break;
            }
        }
    });
    let mut runtime = Runtime {
        child,
        input: Some(input),
        replies,
    };
    let executable = std::env::var_os("APPIMAGE")
        .map(std::path::PathBuf::from)
        .unwrap_or(std::env::current_exe().map_err(|e| e.to_string())?);
    let args: Vec<String> = std::env::args().collect();
    let presentation = args
        .iter()
        .position(|arg| arg == "--presentation")
        .and_then(|index| args.get(index + 1));
    let reply = runtime.call(&json!({"method":"hello", "processId":parent,
        "executable":executable, "instance":instance(), "presentation":presentation,
        "changes":true}))?;
    if let Some(generation) = reply["coordinatorGeneration"].as_str() {
        let mut previous = GENERATION.lock().map_err(|e| e.to_string())?;
        if previous.as_deref() != Some(generation) {
            *previous = Some(generation.to_owned());
            EPOCH.fetch_add(1, Ordering::AcqRel);
        }
    }
    if reply["ok"] != true {
        return Err("Resident handshake failed".into());
    }
    let mut owner = RUNTIME.lock().map_err(|e| e.to_string())?;
    if EXITING.load(Ordering::Acquire) {
        return Err("Operator exiting".into());
    }
    *owner = Some(runtime);
    Ok(())
}

pub fn command(command: Value) -> Result<Value, String> {
    let app = APP.get().ok_or("Operator unavailable")?;
    // Status polls never queue behind an operator command, which may take up
    // to the full deadline. A skipped poll carries no state; Settings and the
    // tray keep their last view. Callers that need state ask for `fresh`.
    let mut owner = if matches!(command["method"].as_str(), Some("state" | "update_sync"))
        && command["fresh"] != true
    {
        match RUNTIME.try_lock() {
            Ok(owner) => owner,
            Err(std::sync::TryLockError::WouldBlock) => return Ok(json!({"ok":true,"busy":true})),
            Err(std::sync::TryLockError::Poisoned(error)) => return Err(error.to_string()),
        }
    } else {
        RUNTIME.lock().map_err(|e| e.to_string())?
    };
    let runtime = owner.as_mut().ok_or("Resident unavailable")?;
    if command.get("operatorEpoch").is_some() && command["operatorEpoch"].as_u64() != Some(epoch())
    {
        return Err("Operator authority changed before dispatch".into());
    }
    let mut command = command;
    if [
        "arm",
        "resume",
        "pause",
        "permission",
        "prepare_update",
        "locked_use",
    ]
    .contains(&command["method"].as_str().unwrap_or(""))
    {
        command["expectedGeneration"] =
            json!(GENERATION.lock().map_err(|e| e.to_string())?.clone());
    }
    let mut reply = match runtime.call(&command) {
        Ok(value) => value,
        Err(error) => {
            crate::diagnostics::record("companion.protocol_error");
            owner.take();
            drop(owner);
            recover();
            return Err(error);
        }
    };
    if let Some(generation) = reply["coordinatorGeneration"].as_str() {
        let mut previous = GENERATION.lock().map_err(|e| e.to_string())?;
        if previous.as_deref() != Some(generation) {
            *previous = Some(generation.to_owned());
            EPOCH.fetch_add(1, Ordering::AcqRel);
        }
    }
    if wakes_loops(&command) {
        crate::state_poll::changed();
    }
    if reply["ok"] != true {
        return Err(reply["error"]
            .as_str()
            .unwrap_or("Native operation failed")
            .into());
    }
    if command["method"] == "state" && stalled(&reply) {
        // The resident answers status polls from a snapshot. It asks its
        // coordinator for a new one before the snapshot is two seconds old,
        // also while idle, so an old one means that the coordinator is lost.
        crate::diagnostics::record("companion.timeout");
        owner.take();
        drop(owner);
        recover();
        return Err("Resident stopped responding; restarting it".into());
    }
    if command["method"] == "state" {
        reply["state"]["version"] = json!(app.package_info().version.to_string());
        reply["state"]["sourceRevision"] = json!(env!("MC_SOURCE_REVISION"));
        reply["state"]["updateInstallSupported"] = json!(std::env::var_os("APPIMAGE").is_some());
    }
    Ok(reply)
}

/// Whether a command can change what the paced loops show. The status loop
/// itself repeats a startup restore, so that must not wake it again at once;
/// the resident reports the change when one succeeds.
fn wakes_loops(command: &Value) -> bool {
    !matches!(
        command["method"].as_str(),
        Some("state" | "update_sync" | "access_startup_restore")
    )
}

/// Whether a resident line reports a change instead of answering a command.
fn changed(line: &Value) -> bool {
    line["event"] == "changed"
}

/// Whether a status reply comes from a snapshot too old to show live state.
fn stalled(reply: &Value) -> bool {
    reply["state"]["stateAgeMs"]
        .as_u64()
        .is_some_and(|age| age > 30_000)
}

pub fn shutdown() {
    EXITING.store(true, Ordering::Release);
    if let Ok(mut owner) = RUNTIME.lock() {
        if let Some(mut runtime) = owner.take() {
            let _ = runtime.call(&json!({"method":"quit"}));
            // The socket/portal close before a replacement is launched.
            for _ in 0..100 {
                if runtime.child.try_wait().ok().flatten().is_some() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
}

pub fn stop_from_shortcut() -> Result<(), String> {
    crate::recovery::person_acted();
    EPOCH.fetch_add(1, Ordering::AcqRel);
    let directory = std::env::var("XDG_RUNTIME_DIR").map_err(|e| e.to_string())?;
    let mut socket = UnixStream::connect(format!(
        "{directory}/machine-control-{}/operator.sock",
        instance()
    ))
    .map_err(|e| e.to_string())?;
    socket
        .set_read_timeout(Some(Duration::from_secs(5)))
        .map_err(|e| e.to_string())?;
    socket
        .set_write_timeout(Some(Duration::from_secs(2)))
        .map_err(|e| e.to_string())?;
    socket
        .write_all(b"{\"method\":\"stop\"}\n")
        .map_err(|e| e.to_string())?;
    let mut frame = Vec::new();
    BufReader::new(socket)
        .take(4097)
        .read_until(b'\n', &mut frame)
        .map_err(|e| e.to_string())?;
    let reply: Value = serde_json::from_slice(&frame).map_err(|e| e.to_string())?;
    if reply["ok"] != true {
        return Err("Stop refused".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn a_change_report_is_not_a_reply_and_an_old_snapshot_is_a_lost_resident() {
        assert!(changed(&json!({"event":"changed"})));
        assert!(!changed(&json!({"ok":true, "state":{"stateAgeMs":0}})));
        assert!(!stalled(&json!({"ok":true, "state":{"stateAgeMs":1_900}})));
        assert!(stalled(&json!({"ok":true, "state":{"stateAgeMs":30_001}})));
    }
    #[test]
    fn a_repeated_startup_restore_does_not_wake_the_loop_that_sends_it() {
        assert!(!wakes_loops(
            &json!({"method":"access_startup_restore", "surface":"desktop"})
        ));
        assert!(!wakes_loops(&json!({"method":"state"})));
        assert!(wakes_loops(&json!({"method":"surface.configure"})));
    }
    #[test]
    fn silent_child_times_out_and_is_reaped_after_protocol_loss() {
        use std::os::fd::{AsRawFd, FromRawFd};
        let mut child = Command::new("/bin/sleep")
            .arg("30")
            .stdin(Stdio::piped())
            .spawn()
            .unwrap();
        let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, child.id(), 0) as i32 };
        assert!(fd >= 0);
        let handle = unsafe { std::fs::File::from_raw_fd(fd) };
        let (_send, replies) = mpsc::channel();
        let input = child.stdin.take().unwrap();
        let mut runtime = Runtime {
            child,
            input: Some(input),
            replies,
        };
        assert_eq!(
            deadline(&json!({"method":"state"})),
            Duration::from_secs(15)
        );
        assert_eq!(
            deadline(&json!({"method":"hello"})),
            Duration::from_secs(30)
        );
        let started = std::time::Instant::now();
        assert!(runtime
            .call_within(&json!({"method":"state"}), Duration::from_secs(1))
            .unwrap_err()
            .contains("did not respond"));
        assert!(started.elapsed() < Duration::from_secs(3));
        drop(runtime);
        let mut poll = libc::pollfd {
            fd: handle.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        assert_eq!(unsafe { libc::poll(&mut poll, 1, 1000) }, 1);
    }
}
