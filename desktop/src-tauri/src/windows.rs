use serde_json::{json, Value};
use std::{
    io::{BufRead, BufReader, Read, Write},
    os::windows::{io::AsRawHandle, process::CommandExt},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicIsize, AtomicU32, AtomicU64, Ordering},
        mpsc, Arc, Mutex, OnceLock,
    },
    time::Duration,
};
use tauri::Manager;
use tauri_plugin_autostart::ManagerExt;
use windows_sys::Win32::{
    Foundation::{CloseHandle, HANDLE},
    System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, TerminateJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_BREAKAWAY_OK, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    },
};

static RUNTIME: Mutex<Option<Runtime>> = Mutex::new(None);
static APP: OnceLock<tauri::AppHandle> = OnceLock::new();
static UAC_SETUP: Mutex<Option<Child>> = Mutex::new(None);
static ENROLL_SETUP: AtomicBool = AtomicBool::new(false);
static UAC_SETUP_ERROR: Mutex<Option<String>> = Mutex::new(None);
static STOP_WINDOW: AtomicIsize = AtomicIsize::new(0);
static STOP_PROCESS: AtomicU32 = AtomicU32::new(0);
static EPOCH: AtomicU64 = AtomicU64::new(0);
static JOB: Mutex<Option<Arc<Job>>> = Mutex::new(None);
static EXITING: AtomicBool = AtomicBool::new(false);
static RECOVERING: AtomicBool = AtomicBool::new(false);
pub fn epoch() -> u64 {
    EPOCH.load(Ordering::Acquire)
}

/// The system-wide monotonic counter, which is the resident's clock too.
pub fn now() -> i64 {
    let mut now = 0;
    unsafe {
        windows_sys::Win32::System::Performance::QueryPerformanceCounter(&mut now);
    }
    now
}

/// Records when a person, or a restore on their behalf, gave this command. The
/// resident refuses to enable access that was stopped or reduced since, also
/// by its own Stop shortcut or notice, which this app learns of only later.
pub fn stamp(command: &mut Value) {
    if command.is_object() && command.get("issuedAt").is_none() {
        command["issuedAt"] = json!(now());
    }
}

/// Stop was used here after this command was given.
fn overtaken(command: &Value) -> bool {
    command["operatorEpoch"]
        .as_u64()
        .is_some_and(|value| value != epoch())
}

/// Private inherited handshake identifies the native Stop message window.
/// Posting never waits for IPC, provider work, or a Tauri event-loop reply.
pub fn stop() -> Result<Value, String> {
    crate::recovery::person_acted();
    EPOCH.fetch_add(1, Ordering::AcqRel);
    crate::state_poll::changed();
    let window = STOP_WINDOW.load(Ordering::Acquire);
    let mut owner = 0;
    if window != 0 {
        unsafe {
            windows_sys::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId(
                window as _,
                &mut owner,
            );
        }
    }
    if window == 0
        || owner == 0
        || owner != STOP_PROCESS.load(Ordering::Acquire)
        || unsafe {
            windows_sys::Win32::UI::WindowsAndMessaging::PostMessageW(window as _, 0x8001, 0, 0)
        } == 0
    {
        return Err("Native Stop unavailable; quit Machine Control to end its resident".into());
    }
    Ok(json!({"ok":true,"queued":true,"effect":"pending"}))
}
struct Job(HANDLE);
// Kernel job handles have no thread affinity; access is owned by RUNTIME.
unsafe impl Send for Job {}
unsafe impl Sync for Job {}
impl Drop for Job {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.0) };
    }
}
fn create_job() -> Result<Arc<Job>, String> {
    unsafe {
        let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if handle.is_null() {
            return Err(std::io::Error::last_os_error().to_string());
        }
        let job = Job(handle);
        let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        limits.BasicLimitInformation.LimitFlags =
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        if SetInformationJobObject(
            handle,
            JobObjectExtendedLimitInformation,
            &limits as *const _ as *const _,
            std::mem::size_of_val(&limits) as u32,
        ) == 0
        {
            return Err(std::io::Error::last_os_error().to_string());
        }
        Ok(Arc::new(job))
    }
}
struct Runtime {
    child: Child,
    input: ChildStdin,
    replies: mpsc::Receiver<Result<Value, String>>,
    _job: Arc<Job>,
}
/// Native startup includes bounded session/STA initialization and the policy
/// child's own 15-second handshake. Ordinary operator calls outlast the
/// resident's 5-second policy calls, so a slow policy is reported by the
/// resident instead of ending it.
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

    fn call_within(&mut self, command: &Value, timeout: Duration) -> Result<Value, String> {
        if self.child.try_wait().map_err(|e| e.to_string())?.is_some() {
            crate::diagnostics::record("companion.exited");
            return Err("Resident stopped; restarting it".into());
        }
        let line = serde_json::to_vec(command).map_err(|e| e.to_string())?;
        if line.len() > 65536 {
            return Err("Operator command is too large".into());
        }
        // Covers blocked writes as well as reads. Terminating our private job
        // closes the pipe; a late reply can never be reused for another call.
        let (finished, deadline) = mpsc::channel::<()>();
        let job = self._job.clone();
        std::thread::spawn(move || {
            if matches!(
                deadline.recv_timeout(timeout + Duration::from_secs(1)),
                Err(mpsc::RecvTimeoutError::Timeout)
            ) {
                unsafe {
                    TerminateJobObject(job.0, 1);
                }
            }
        });
        let _finished = finished;
        self.input.write_all(&line).map_err(|e| e.to_string())?;
        self.input.write_all(b"\n").map_err(|e| e.to_string())?;
        self.input.flush().map_err(|e| e.to_string())?;
        let reply = self.replies.recv_timeout(timeout).map_err(|_| {
            crate::diagnostics::record(match command["method"].as_str() {
                Some("hello") => "companion.startup_timeout",
                Some("state") => "companion.state_timeout",
                _ => "companion.timeout",
            });
            "Resident did not respond; restarting it".to_string()
        })??;
        Ok(reply)
    }
}
impl Drop for Runtime {
    fn drop(&mut self) {
        // Kill-on-close covers descendants including the private Cua daemon.
        // Never target a PID obtained from a writable file.
        unsafe {
            TerminateJobObject(self._job.0, 0);
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

pub fn start(app: &tauri::AppHandle) -> Result<(), String> {
    APP.set(app.clone())
        .map_err(|_| "Operator already initialized")?;
    let app = app.clone();
    std::thread::spawn(move || {
        if spawn_runtime(&app, true).is_err() {
            crate::diagnostics::record("resident.unavailable");
            recover();
        }
    });
    Ok(())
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
            // Exit, protected helper setup and an already restored resident
            // each own the runtime instead.
            if EXITING.load(Ordering::Acquire)
                || UAC_SETUP
                    .lock()
                    .map(|setup| setup.is_some())
                    .unwrap_or(true)
                || RUNTIME.lock().map(|owner| owner.is_some()).unwrap_or(true)
            {
                break;
            }
            match spawn_runtime(&app, false) {
                Ok(()) => {
                    crate::recovery::resident_started();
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

fn bundled_runtime(app: &tauri::AppHandle) -> Result<std::path::PathBuf, String> {
    Ok(app
        .path()
        .resource_dir()
        .map_err(|e| e.to_string())?
        .join("runtime/machine-control-windows.exe"))
}

pub fn launch_option(name: &str) -> Option<String> {
    let args: Vec<_> = std::env::args().collect();
    args.iter()
        .position(|arg| arg == name)
        .and_then(|index| args.get(index + 1).cloned())
}

pub fn instance() -> String {
    launch_option("--instance").unwrap_or_else(|| "desktop".into())
}

/// `interactive` launches may open Settings; a supervised restart never does.
fn spawn_runtime(app: &tauri::AppHandle, interactive: bool) -> Result<(), String> {
    let bundled = bundled_runtime(app)?;
    let mut resolver = Command::new(&bundled)
        .arg("uac-resolve")
        .creation_flags(0x08000000)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| {
            crate::diagnostics::record("companion.resolve_failed");
            e.to_string()
        })?;
    crate::companion_resolution::wait(&mut resolver, crate::companion_resolution::TIMEOUT, || {
        EXITING.load(Ordering::Acquire)
    })
    .map_err(|failure| {
        crate::diagnostics::record(failure.code());
        "Companion verification did not complete; restart Machine Control".to_string()
    })?;
    let resolved = resolver.wait_with_output().map_err(|e| e.to_string())?;
    if !resolved.status.success() {
        crate::diagnostics::record("companion.resolve_failed");
        return Err("Could not verify the UAC companion installation".into());
    }
    let executable = std::path::PathBuf::from(
        String::from_utf8(resolved.stdout)
            .map_err(|e| e.to_string())?
            .trim(),
    );
    let job = create_job().inspect_err(|_| {
        crate::diagnostics::record("companion.job_failed");
    })?;
    // Publish before creating a child; exit can cancel an incomplete startup.
    {
        let mut owner = JOB.lock().map_err(|e| e.to_string())?;
        if EXITING.load(Ordering::Acquire) {
            return Err("Operator exiting".into());
        }
        *owner = Some(job.clone());
    }
    let mut child = Command::new(executable)
        .arg("desktop")
        .args(["--instance", &instance()])
        .args(
            launch_option("--presentation")
                .map(|profile| ["--presentation".into(), profile])
                .into_iter()
                .flatten(),
        )
        .creation_flags(0x08000000) // CREATE_NO_WINDOW; this is an ordinary Medium companion.
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| {
            crate::diagnostics::record("companion.launch_failed");
            e.to_string()
        })?;
    // The child waits for our anonymous handshake before starting its agent
    // endpoint/provider. Job assignment therefore precedes all control.
    if unsafe { AssignProcessToJobObject(job.0, child.as_raw_handle() as HANDLE) } == 0 {
        let error = std::io::Error::last_os_error().to_string();
        crate::diagnostics::record("companion.job_failed");
        let _ = child.kill();
        let _ = child.wait();
        return Err(error);
    }
    if EXITING.load(Ordering::Acquire) {
        let _ = child.kill();
        let _ = child.wait();
        return Err("Operator exiting".into());
    }
    if let Some(stderr) = child.stderr.take() {
        crate::diagnostics::drain(stderr);
    }
    let input = child.stdin.take().ok_or("Resident input missing")?;
    let output = child.stdout.take().ok_or("Resident output missing")?;
    let (send, replies) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut reader = BufReader::new(output);
        loop {
            let value = read_reply(&mut reader);
            if value.as_ref().is_ok_and(is_change_report) {
                crate::state_poll::changed();
                continue;
            }
            let terminal = value.is_err();
            if send.send(value).is_err() || terminal {
                break;
            }
        }
        // The resident ended. Look now, so that a lost one is restarted.
        crate::state_poll::changed();
    });
    let mut runtime = Runtime {
        child,
        input,
        replies,
        _job: job,
    };
    let hello =
        runtime.call(&json!({"method":"hello", "processId":std::process::id(), "events":true}))?;
    if EXITING.load(Ordering::Acquire) {
        return Err("Operator exiting".into());
    }
    STOP_PROCESS.store(runtime.child.id(), Ordering::Release);
    STOP_WINDOW.store(
        hello["stopWindow"].as_i64().unwrap_or(0) as isize,
        Ordering::Release,
    );
    *RUNTIME.lock().map_err(|e| e.to_string())? = Some(runtime);
    crate::state_poll::changed();
    let args: Vec<_> = std::env::args().collect();
    if interactive
        && (args.iter().any(|arg| arg == "--settings" || arg == "--gui")
            || (hello["presentation"]["profile"] == "personal"
                && !args.iter().any(|arg| arg == "--background")))
    {
        let ui = app.clone();
        let _ = app.run_on_main_thread(move || {
            let _ = crate::show_settings(&ui, None);
        });
    }
    Ok(())
}

/// Polls and log reads. Anything else can change what the status loop shows.
fn reads_only(method: &str) -> bool {
    matches!(method, "state" | "update_sync") || method.starts_with("logs.")
}

/// Sent between replies when an idle resident turns active.
fn is_change_report(value: &Value) -> bool {
    value["event"] == "changed"
}

/// Whether the status loop has something new to show. It retries a saved choice
/// itself at each poll, so one that restored nothing must not start the next.
fn changes_status(method: &str, result: &Result<Value, String>) -> bool {
    match method {
        "access_startup_restore" => result.as_ref().is_ok_and(|reply| reply["restored"] == true),
        _ => !reads_only(method),
    }
}

pub fn command(mut command: Value) -> Result<Value, String> {
    stamp(&mut command);
    let method = command["method"].as_str().unwrap_or("").to_owned();
    let result = dispatch(command);
    if changes_status(&method, &result) {
        crate::state_poll::changed();
    }
    result
}

/// How long the resident's monitor has not published. An idle one renews its
/// snapshot for a poll, and one that never published counts from its start.
fn monitor_lost(reply: &Value) -> bool {
    reply["state"]["stateAgeMs"]
        .as_u64()
        .is_some_and(|age| age > 30_000)
}

fn dispatch(command: Value) -> Result<Value, String> {
    if command["method"] == "stop" {
        return stop();
    }
    if overtaken(&command) {
        return Err("Operator work cancelled by Stop".into());
    }
    // Reject overload instead of growing a queue behind a slow companion.
    let skippable = command["fresh"] != true;
    let Some(_permit) = command_permit(command["method"].as_str().unwrap_or(""), skippable)? else {
        // A skipped metadata poll has no new state or authority. Let Settings
        // retain its form until the next poll instead of treating contention
        // with operator/update work as a lost resident.
        return Ok(json!({"ok":true,"busy":true}));
    };
    if overtaken(&command) {
        return Err("Operator work cancelled by Stop".into());
    }
    let app = APP.get().ok_or("Operator unavailable")?;
    if command["method"] == "permission.uac"
        || (command["method"] == "permission" && command["permission"] == "lockedUse")
    {
        let mut setup = UAC_SETUP.lock().map_err(|e| e.to_string())?;
        if setup.is_some() {
            return Err("Protected helper setup is already running".into());
        }
        {
            let mut owner = RUNTIME.lock().map_err(|e| e.to_string())?;
            let runtime = owner.as_mut().ok_or("Resident unavailable")?;
            let reply = runtime.call(&json!({"method":"prepare_update"}))?;
            if reply["ok"] != true {
                return Err("Stop access and finish approval before protected helper setup".into());
            }
            owner.take();
        }
        let mut launch = Command::new(bundled_runtime(app)?);
        launch
            .arg(
                if command["method"] == "permission.uac" && command["upgrade"] == true {
                    "uac-update-setup"
                } else if command["method"] == "permission.uac" {
                    "uac-setup"
                } else {
                    "unlock-desktop-setup"
                },
            )
            .creation_flags(0x08000000);
        if command["remove"] == true {
            launch.arg("--remove");
        }
        match launch.spawn() {
            Ok(child) => {
                wake_after(&child);
                ENROLL_SETUP.store(
                    command["method"] == "permission" && command["remove"] != true,
                    Ordering::Release,
                );
                *setup = Some(child);
                *UAC_SETUP_ERROR.lock().map_err(|e| e.to_string())? = None;
            }
            Err(error) => {
                spawn_runtime(app, true).inspect_err(|_| recover())?;
                return Err(error.to_string());
            }
        }
        return Ok(json!({"ok":true}));
    }
    {
        let mut setup = UAC_SETUP.lock().map_err(|e| e.to_string())?;
        if let Some(child) = setup.as_mut() {
            if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                setup.take();
                if !status.success() {
                    *UAC_SETUP_ERROR.lock().map_err(|e| e.to_string())? = Some(
                        "Protected helper setup was cancelled or failed. No access was enabled."
                            .into(),
                    );
                }
                spawn_runtime(app, true).inspect_err(|_| recover())?;
                if ENROLL_SETUP.swap(false, Ordering::AcqRel) && status.success() {
                    let mut owner = RUNTIME.lock().map_err(|e| e.to_string())?;
                    let runtime = owner.as_mut().ok_or("Resident unavailable")?;
                    let enabled = runtime.call(&json!({"method":"locked_use","enabled":true}))?;
                    if enabled["ok"] != true {
                        *UAC_SETUP_ERROR.lock().map_err(|e| e.to_string())? = Some(
                            "Unlock setup completed. Enable covered desktop access in Access."
                                .into(),
                        );
                    }
                }
            } else {
                return Ok(json!({"ok":true,"setupPending":true}));
            }
        }
    }
    if command["method"] == "startup" {
        match command["enabled"].as_bool() {
            Some(true) => app.autolaunch().enable(),
            Some(false) => app.autolaunch().disable(),
            None => return Err("Choose a startup preference".into()),
        }
        .map_err(|e| e.to_string())?;
        return Ok(json!({"ok":true}));
    }
    let mut owner = RUNTIME.lock().map_err(|e| e.to_string())?;
    let runtime = owner.as_mut().ok_or("Resident unavailable")?;
    // Waiting for the owner, or for setup to restart it, can take seconds.
    if overtaken(&command) {
        return Err("Operator work cancelled by Stop".into());
    }
    let mut reply = match runtime.call(&command) {
        Ok(value) => value,
        Err(error) => {
            crate::diagnostics::record("companion.protocol_error");
            // A broken private transport is terminal, never resynchronize or
            // replay mutating requests. Drop the complete owned process job.
            STOP_WINDOW.store(0, Ordering::Release);
            owner.take();
            drop(owner);
            recover();
            return Err(error);
        }
    };
    if reply["ok"] != true {
        return Err(reply["error"]
            .as_str()
            .unwrap_or("Native operation failed")
            .into());
    }
    if command["method"] == "state" && monitor_lost(&reply) {
        crate::diagnostics::record("companion.state_timeout");
        STOP_WINDOW.store(0, Ordering::Release);
        owner.take();
        drop(owner);
        recover();
        return Err("Resident stopped responding; restarting it".into());
    }
    // Before its first snapshot the resident has no state to show yet.
    if command["method"] == "state" && reply["busy"] != true {
        reply["state"]["uac"]["setupError"] =
            json!(UAC_SETUP_ERROR.lock().map_err(|e| e.to_string())?.clone());
        reply["state"]["lockedUse"]["setupError"] =
            json!(UAC_SETUP_ERROR.lock().map_err(|e| e.to_string())?.clone());
        reply["state"]["sourceRevision"] = json!(env!("MC_SOURCE_REVISION"));
        reply["state"]["version"] = json!(app.package_info().version.to_string());
        reply["state"]["startOnLogin"] =
            json!(app.autolaunch().is_enabled().map_err(|e| e.to_string())?);
    }
    Ok(reply)
}

/// The status loop finishes protected setup once its process has ended.
fn wake_after(child: &Child) {
    use std::os::windows::io::AsHandle;
    let Ok(process) = child.as_handle().try_clone_to_owned() else {
        return;
    };
    std::thread::spawn(move || {
        unsafe {
            windows_sys::Win32::System::Threading::WaitForSingleObject(
                process.as_raw_handle() as HANDLE,
                windows_sys::Win32::System::Threading::INFINITE,
            );
        }
        crate::state_poll::changed();
    });
}

pub fn shutdown() {
    EXITING.store(true, Ordering::Release);
    EPOCH.fetch_add(1, Ordering::AcqRel);
    STOP_WINDOW.store(0, Ordering::Release);
    // Exit hooks run on Tauri's event thread. Kill the owned job without
    // acquiring the IPC owner or waiting for any companion/provider reply.
    if let Ok(mut job) = JOB.lock() {
        if let Some(job) = job.take() {
            unsafe {
                TerminateJobObject(job.0, 0);
            }
        }
    }
}

static COMMAND_GATE: Mutex<()> = Mutex::new(());

/// `skippable` status polls return no permit while the gate is held. Callers
/// that need state (`fresh`) wait like an operator command.
fn command_permit(
    method: &str,
    skippable: bool,
) -> Result<Option<std::sync::MutexGuard<'static, ()>>, String> {
    // Housekeeping never queues ahead of the person. A real operator command
    // gets a short bounded opportunity to acquire IPC on its background worker.
    let until = std::time::Instant::now() + Duration::from_millis(500);
    loop {
        match COMMAND_GATE.try_lock() {
            Ok(permit) => return Ok(Some(permit)),
            Err(std::sync::TryLockError::Poisoned(_)) => return Err("Operator unavailable".into()),
            Err(std::sync::TryLockError::WouldBlock) => {
                if skippable && matches!(method, "state" | "update_sync") {
                    return Ok(None);
                }
                if method == "logs.diagnostic" || std::time::Instant::now() >= until {
                    return Err("Resident is busy; try again".into());
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
}

fn read_reply(reader: &mut impl BufRead) -> Result<Value, String> {
    let mut bytes = Vec::new();
    reader
        .take(1024 * 1024 + 1)
        .read_until(b'\n', &mut bytes)
        .map_err(|e| e.to_string())?;
    if bytes.len() > 1024 * 1024 || bytes.last() != Some(&b'\n') {
        return Err("Resident reply missing, truncated or too large".into());
    }
    serde_json::from_slice(&bytes).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reply_framing_is_bounded_and_terminal_on_corruption() {
        assert!(read_reply(&mut &b"{\"ok\":true}\n"[..]).is_ok());
        for frame in [&b"{}"[..], &b"invalid\n"[..], &b""[..]] {
            assert!(read_reply(&mut &frame[..]).is_err());
        }
        let frame = vec![b'x'; 2 * 1024 * 1024];
        let mut remaining = &frame[..];
        assert!(read_reply(&mut remaining).is_err());
        assert!(remaining.len() >= 1024 * 1024 - 1);
    }

    #[test]
    fn only_a_change_report_is_kept_from_the_reply_channel() {
        assert!(is_change_report(&json!({"event":"changed"})));
        assert!(!is_change_report(&json!({"ok":true})));
        assert!(!is_change_report(
            &json!({"ok":true, "state":{"event":"changed"}})
        ));
        for method in ["state", "update_sync", "logs.query"] {
            assert!(reads_only(method));
        }
        for method in ["pause", "surface.configure", "permission.uac", ""] {
            assert!(!reads_only(method));
        }
    }

    #[test]
    fn a_saved_choice_that_restored_nothing_does_not_start_the_next_poll() {
        let restore = "access_startup_restore";
        assert!(!changes_status(restore, &Err("not ready".into())));
        assert!(!changes_status(
            restore,
            &Ok(json!({"ok":true, "restored":false}))
        ));
        assert!(changes_status(
            restore,
            &Ok(json!({"ok":true, "restored":true}))
        ));
        assert!(changes_status("surface.configure", &Err("refused".into())));
        assert!(!changes_status("state", &Ok(json!({"ok":true}))));
    }

    #[test]
    fn a_monitor_that_never_published_is_lost_after_the_same_time() {
        let first = |age: u64| json!({"ok":true, "busy":true, "state":{"unpublished":true, "stateAgeMs":age}});
        assert!(!monitor_lost(&first(5_000)));
        assert!(monitor_lost(&first(30_001)));
        assert!(!monitor_lost(&json!({"ok":true, "busy":true})));
    }

    #[test]
    fn a_command_keeps_the_time_it_was_first_given() {
        let mut first = json!({"method":"surface.configure"});
        stamp(&mut first);
        let given = first["issuedAt"].as_i64().unwrap();
        assert!(given > 0);
        stamp(&mut first);
        assert_eq!(first["issuedAt"], given);
        let mut later = json!({"method":"surface.configure"});
        stamp(&mut later);
        assert!(later["issuedAt"].as_i64().unwrap() >= given);
    }

    #[test]
    fn housekeeping_refuses_and_operator_admission_remains_bounded() {
        let _occupied = COMMAND_GATE.lock().unwrap();
        let started = std::time::Instant::now();
        assert!(command_permit("state", true).unwrap().is_none());
        assert!(command_permit("update_sync", true).unwrap().is_none());
        assert_eq!(
            command(json!({"method":"state"})).unwrap(),
            json!({"ok":true,"busy":true})
        );
        assert!(started.elapsed() < Duration::from_millis(250));
        assert!(command_permit("pause", true).is_err());
        assert!(command_permit("state", false).is_err());
        assert!(started.elapsed() < Duration::from_secs(2));
    }

    fn delayed_reply() -> Runtime {
        let job = create_job().unwrap();
        let mut child = Command::new("powershell.exe")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                r#"$null=[Console]::ReadLine(); Start-Sleep -Seconds 6; [Console]::WriteLine('{"ok":true}')"#,
            ])
            .creation_flags(0x08000000)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        assert_ne!(
            unsafe { AssignProcessToJobObject(job.0, child.as_raw_handle() as HANDLE) },
            0
        );
        let input = child.stdin.take().unwrap();
        let output = child.stdout.take().unwrap();
        let (send, replies) = mpsc::sync_channel(1);
        std::thread::spawn(move || {
            let _ = send.send(read_reply(&mut BufReader::new(output)));
        });
        Runtime {
            child,
            input,
            replies,
            _job: job,
        }
    }

    #[test]
    fn delayed_startup_has_its_own_budget_and_normal_calls_stay_bounded() {
        let mut startup = delayed_reply();
        assert_eq!(
            startup.call(&json!({"method":"hello"})).unwrap()["ok"],
            true
        );
        drop(startup);
        assert_eq!(
            deadline(&json!({"method":"state"})),
            Duration::from_secs(15)
        );
        assert_eq!(
            deadline(&json!({"method":"hello"})),
            Duration::from_secs(30)
        );
        let mut ready = delayed_reply();
        let started = std::time::Instant::now();
        assert!(ready
            .call_within(&json!({"method":"state"}), Duration::from_secs(3))
            .is_err());
        assert!(started.elapsed() < Duration::from_secs(6));
        drop(ready);
    }

    #[test]
    fn blocked_companion_write_has_a_deadline_and_owned_cleanup() {
        let handle = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
        assert!(!handle.is_null());
        let job = Arc::new(Job(handle));
        let mut child = Command::new("powershell.exe")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Start-Sleep -Seconds 30",
            ])
            .creation_flags(0x08000000)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        assert_ne!(
            unsafe { AssignProcessToJobObject(job.0, child.as_raw_handle() as HANDLE) },
            0
        );
        let input = child.stdin.take().unwrap();
        let (_keep_reply_open, replies) = mpsc::sync_channel(1);
        let mut runtime = Runtime {
            child,
            input,
            replies,
            _job: job,
        };
        let started = std::time::Instant::now();
        assert!(runtime
            .call_within(
                &json!({"payload":"x".repeat(65000)}),
                Duration::from_secs(5)
            )
            .is_err());
        assert!(started.elapsed() < Duration::from_secs(9));
        // The caller treats every protocol failure as terminal and drops the
        // owner. Keep the kernel process handle to independently prove exit.
        let process = unsafe {
            windows_sys::Win32::System::Threading::OpenProcess(
                windows_sys::Win32::System::Threading::PROCESS_SYNCHRONIZE,
                0,
                runtime.child.id(),
            )
        };
        assert!(!process.is_null());
        drop(runtime);
        assert_eq!(
            unsafe { windows_sys::Win32::System::Threading::WaitForSingleObject(process, 1000) },
            0
        );
        unsafe {
            CloseHandle(process);
        }
        // Stop posts directly even while the IPC owner is held.
        let _owner = RUNTIME.lock().unwrap();
        let stopped = std::time::Instant::now();
        let _ = stop();
        assert!(stopped.elapsed() < Duration::from_millis(250));
    }
}
