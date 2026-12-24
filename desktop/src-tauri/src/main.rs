#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
use serde_json::{json, Value};
#[cfg(target_os = "macos")]
use std::ffi::{CStr, CString};
use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::TrayIconBuilder,
    Emitter, Manager,
};
use tauri_plugin_updater::UpdaterExt;
#[cfg(any(target_os = "windows", test))]
mod companion_resolution;
mod diagnostics;
#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "macos")]
mod mac_instance;
mod native_queue;
mod recovery;
mod restart;
mod state_poll;
mod update_resume;
mod updates;
#[cfg(target_os = "windows")]
mod windows;
#[cfg(target_os = "windows")]
mod windows_cli;

#[cfg(target_os = "macos")]
extern "C" {
    fn mc_desktop_mode(input: *const libc::c_char) -> i32;
    fn mc_desktop_on_change(callback: extern "C" fn());
    fn mc_desktop_start(path: *const libc::c_char) -> *mut libc::c_char;
    fn mc_desktop_command(input: *const libc::c_char) -> *mut libc::c_char;
    fn mc_desktop_command_async(
        input: *const libc::c_char,
        context: *mut libc::c_void,
        completion: extern "C" fn(*mut libc::c_void, *mut libc::c_char),
    );
}

#[cfg(target_os = "macos")]
extern "C" fn operator_completed(context: *mut libc::c_void, reply: *mut libc::c_char) {
    // Swift calls exactly once, including dependency timeout/cancellation.
    let sender = unsafe {
        Box::from_raw(context.cast::<tauri::async_runtime::Sender<Result<Value, String>>>())
    };
    let _ = sender.try_send(decode(reply));
}

#[cfg(all(test, target_os = "macos"))]
mod operator_callback_tests {
    use super::*;
    #[test]
    fn callback_delivers_owned_reply_without_blocking_a_receiver() {
        let (sender, mut receiver) = tauri::async_runtime::channel::<Result<Value, String>>(1);
        let context = Box::into_raw(Box::new(sender));
        let reply = CString::new(r#"{"ok":false,"error":"operator_dependency_timeout"}"#).unwrap();
        operator_completed(context.cast(), unsafe { libc::strdup(reply.as_ptr()) });
        assert_eq!(
            receiver.try_recv().unwrap().unwrap_err(),
            "operator_dependency_timeout"
        );
    }

    #[test]
    fn operator_state_keeps_update_projection_with_native_fields() {
        let native = json!({"ok":true,"state":{"presentation":{"profile":"minimal"}}});
        let projected = operator_projection(true, native.clone());
        assert_eq!(projected["state"]["updates"], updates::status());
        assert_eq!(
            projected["state"]["presentation"],
            native["state"]["presentation"]
        );
        assert_eq!(operator_projection(false, native.clone()), native);
    }
}

#[cfg(target_os = "macos")]
fn decode(pointer: *mut libc::c_char) -> Result<Value, String> {
    if pointer.is_null() {
        return Err("Native resident returned no result".into());
    }
    // The bridge returns a strdup-owned JSON string; consume it exactly once.
    let parsed = unsafe {
        let text = CStr::from_ptr(pointer).to_string_lossy().into_owned();
        libc::free(pointer.cast());
        serde_json::from_str::<Value>(&text).map_err(|e| e.to_string())
    }?;
    if parsed["ok"] != true {
        return Err(parsed["error"]
            .as_str()
            .unwrap_or("Native operation failed")
            .into());
    }
    Ok(parsed)
}

#[cfg(target_os = "macos")]
fn platform_command(command: Value) -> Result<Value, String> {
    let input = CString::new(command.to_string()).map_err(|e| e.to_string())?;
    decode(unsafe { mc_desktop_command(input.as_ptr()) })
}
#[cfg(target_os = "windows")]
fn platform_command(command: Value) -> Result<Value, String> {
    windows::command(command)
}
#[cfg(target_os = "linux")]
fn platform_command(command: Value) -> Result<Value, String> {
    linux::command(command)
}
#[cfg(not(any(target_os = "macos", target_os = "windows", target_os = "linux")))]
fn platform_command(_: Value) -> Result<Value, String> {
    Err("Desktop workstation control is currently available on macOS; this platform adapter is not installed".into())
}

fn operator_projection(state_request: bool, mut reply: Value) -> Value {
    if state_request {
        reply["state"]["updates"] = updates::status();
    }
    reply
}

fn native_command(command: Value) -> Result<Value, String> {
    if command["method"] == "logs.open" {
        let reply = platform_command(json!({"method":"logs.location"}))?;
        let path = reply["path"].as_str().ok_or("Log folder unavailable")?;
        #[cfg(target_os = "macos")]
        let status = std::process::Command::new("/usr/bin/open")
            .arg(path)
            .status();
        #[cfg(target_os = "windows")]
        let status = std::process::Command::new("explorer.exe")
            .arg(path)
            .status();
        #[cfg(target_os = "linux")]
        let status = std::process::Command::new("xdg-open").arg(path).status();
        status.map_err(|_| "Could not open log folder")?;
        return Ok(json!({"ok":true}));
    }
    let state_request = command["method"] == "state";
    Ok(operator_projection(
        state_request,
        platform_command(command)?,
    ))
}

#[tauri::command]
fn check_update(app: tauri::AppHandle, window: tauri::WebviewWindow) -> Result<Value, String> {
    if window.label() != "main" {
        return Err("Operator window required".into());
    }
    updates::check(&app, "manual")
}

/// Run one operator command on the native thread from a blocking worker.
/// Never call this from the macOS main thread. A status read skipped while
/// other operator work held the resident (`busy`) is retried, never mistaken
/// for a state without access.
pub(crate) fn native_blocking(app: &tauri::AppHandle, command: Value) -> Result<Value, String> {
    // Retries below keep the time of the first attempt.
    #[cfg(target_os = "windows")]
    let command = {
        let mut command = command;
        windows::stamp(&mut command);
        command
    };
    // Longer than one companion call, which may hold the resident for 15 s.
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    loop {
        let (send, receive) = std::sync::mpsc::channel();
        let request = command.clone();
        schedule_native(app, move || {
            let _ = send.send(native_command(request));
        })?;
        let reply = receive
            .recv_timeout(deadline.saturating_duration_since(std::time::Instant::now()))
            .map_err(|_| "Native operation did not complete".to_string())?;
        // Windows bounds how long a call waits for its command gate.
        let busy = match &reply {
            Ok(value) => value["busy"] == true,
            Err(error) => error == "Resident is busy; try again",
        };
        if !busy {
            return reply;
        }
        if std::time::Instant::now() >= deadline {
            return Err("Resident is busy; try again".into());
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
}

/// Use the same platform Stop path as the tray, which is asynchronous on
/// Windows, then wait until the resident reports every consent Off.
fn stop_access_for_update(app: &tauri::AppHandle, target: &str) -> Result<Option<Value>, String> {
    let state = native_blocking(app, json!({"method":"state", "fresh":true}))?["state"].clone();
    // Standing policy is not operator consent; the native update gate decides.
    if update_resume::standing(&state) || !update_resume::access_on(&state) {
        return Ok(None);
    }
    let plan = update_resume::capture(&state, target, update_resume::now());
    if let Some(plan) = &plan {
        update_resume::save(app, plan)?;
    }
    let stopped = (|| -> Result<(), String> {
        native_blocking(app, json!({"method":"stop_for_update"}))?;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            let reply = native_blocking(app, json!({"method":"state", "fresh":true}))?;
            if !update_resume::access_on(&reply["state"]) {
                return Ok(());
            }
            if std::time::Instant::now() >= deadline {
                return Err("Access did not stop; the update was not installed".into());
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
    })();
    if let Err(error) = stopped {
        if let Some(plan) = &plan {
            update_resume::restore_after_failure(app, plan, |command| {
                native_blocking(app, command)
            });
        }
        return Err(error);
    }
    diagnostics::record("update.access.stopped");
    Ok(plan)
}

// AT-SPI can call back into this GTK application while the resident handles
// another application. Never wait for Linux IPC on GTK's event thread.
fn schedule_native(
    app: &tauri::AppHandle,
    task: impl FnOnce() + Send + 'static,
) -> Result<(), String> {
    #[cfg(any(target_os = "linux", target_os = "windows"))]
    {
        let _ = app;
        tauri::async_runtime::spawn_blocking(task);
        Ok(())
    }
    #[cfg(not(any(target_os = "linux", target_os = "windows")))]
    app.run_on_main_thread(task).map_err(|e| e.to_string())
}

#[tauri::command]
async fn operator_command(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    command: Value,
) -> Result<Value, String> {
    if matches!(
        command["method"].as_str(),
        Some("access_startup_restore" | "stop_for_update")
    ) {
        return Err("Internal operator command".into());
    }
    if window.label() != "main" {
        let method = command["method"].as_str().unwrap_or("");
        if window.label() != "control-notice"
            || ![
                "state",
                "start_control",
                "defer_control",
                "pause",
                "cancel_control",
            ]
            .contains(&method)
        {
            return Err("Operator window required".into());
        }
    }
    // A person's action supersedes access a resident restart would restore,
    // including any status observed while it was running.
    let acts = !matches!(
        command["method"].as_str(),
        Some("state" | "update_sync" | "logs.query" | "logs.preview" | "logs.location")
            | Some("logs.open" | "logs.export")
    );
    if acts {
        recovery::person_acted();
    }
    let reply = operator_dispatch(app, command).await;
    if acts {
        recovery::person_acted();
    }
    reply
}

async fn operator_dispatch(app: tauri::AppHandle, command: Value) -> Result<Value, String> {
    #[cfg(target_os = "linux")]
    if command["method"] == "stop" {
        linux::stop_from_shortcut()?;
        return Ok(json!({"ok":true}));
    }
    #[cfg(any(target_os = "windows", target_os = "linux"))]
    let mut command = command;
    #[cfg(target_os = "linux")]
    {
        command["operatorEpoch"] = json!(linux::epoch());
    }
    #[cfg(target_os = "windows")]
    {
        if command["method"] == "stop" {
            return windows::stop();
        }
        command["operatorEpoch"] = json!(windows::epoch());
        command["issuedAt"] = json!(windows::now());
    }
    #[cfg(target_os = "macos")]
    let state_request = command["method"] == "state";
    let permit = native_queue::Permit::acquire()?;
    let (send, mut receive) = tauri::async_runtime::channel::<Result<Value, String>>(1);
    schedule_native(&app, move || {
        let _permit = permit;
        // A closed caller must not dispatch a queued mutation later.
        if !send.is_closed() {
            #[cfg(target_os = "macos")]
            {
                let input = CString::new(command.to_string()).expect("JSON has no literal NUL");
                let context = Box::into_raw(Box::new(send));
                unsafe {
                    mc_desktop_command_async(input.as_ptr(), context.cast(), operator_completed)
                };
            }
            #[cfg(not(target_os = "macos"))]
            let _ = send.try_send(native_command(command));
        }
    })
    .map_err(|e| e.to_string())?;
    let reply = receive.recv().await.ok_or("Native operation interrupted")?;
    #[cfg(target_os = "macos")]
    let reply = reply.map(|value| operator_projection(state_request, value));
    reply
}

#[tauri::command]
async fn restart_application(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
) -> Result<(), String> {
    if window.label() != "main" {
        return Err("Operator window required".into());
    }
    let (send, mut receive) = tauri::async_runtime::channel(1);
    let handle = app.clone();
    schedule_native(&app, move || {
        if send.is_closed() {
            return;
        }
        #[cfg(target_os = "windows")]
        let result = {
            let _ = native_command(json!({"method":"prepare_exit"}));
            restart::request(&handle)
        };
        #[cfg(target_os = "linux")]
        let result = {
            let _ = native_command(json!({"method":"prepare_exit"}));
            restart::request(&handle)
        };
        #[cfg(target_os = "macos")]
        let result = native_command(json!({"method":"prepare_exit"}))
            .and_then(|_| restart::request(&handle));
        let _ = send.try_send(result);
    })
    .map_err(|e| e.to_string())?;
    receive.recv().await.ok_or("Native restart interrupted")?
}

/// Keep the lifecycle gate in native code, outside the web presentation.
#[tauri::command]
async fn install_update(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    version: String,
) -> Result<(), String> {
    if window.label() != "main" {
        return Err("Operator window required".into());
    }
    #[cfg(target_os = "linux")]
    if std::env::var_os("APPIMAGE").is_none() {
        return Err("Install Debian updates with the package manager".into());
    }
    updates::begin_install(&version)?;
    let result = perform_install(app, version).await;
    updates::finish_install(&result);
    result
}

async fn perform_install(app: tauri::AppHandle, version: String) -> Result<(), String> {
    let updater = app
        .updater_builder()
        .header("X-Check-Reason", "manual")
        .map_err(|e| e.to_string())?
        .timeout(std::time::Duration::from_secs(20));
    #[cfg(target_os = "windows")]
    let updater = {
        let exit = app.clone();
        updater.on_before_exit(move || {
            windows::shutdown();
            exit.cleanup_before_exit();
        })
    };
    let mut update = updater
        .build()
        .map_err(|e| e.to_string())?
        .check()
        .await
        .map_err(|e| e.to_string())?
        .ok_or("No update is available")?;
    if update.version != version {
        return Err("Update changed; check again before installing".into());
    }
    update.timeout = Some(std::time::Duration::from_secs(120));
    let bytes = update
        .download(|_, _| {}, || {})
        .await
        .map_err(|e| e.to_string())?;
    updates::installing();
    // Stop only after a verified download, so a failed fetch never interrupts
    // access. The updated client restores the recorded surface choices.
    let resume = {
        let app = app.clone();
        let target = update.version.clone();
        tauri::async_runtime::spawn_blocking(move || stop_access_for_update(&app, &target))
            .await
            .map_err(|e| e.to_string())??
    };
    let (send, receive) = std::sync::mpsc::channel();
    let restart = app.clone();
    schedule_native(&app, move || {
        // Check immediately before replacement on the resident's serial
        // main thread. No grant or approval can race bundle replacement.
        let result = native_command(json!({"method":"prepare_update", "targetVersion":version}))
            .and_then(|_| update.install(bytes).map_err(|e| e.to_string()))
            .and_then(|_| restart::request(&restart));
        if result.is_err() {
            let _ = native_command(json!({"method":"cancel_update"}));
            if let Some(plan) = &resume {
                update_resume::restore_after_failure(&restart, plan, native_command);
            }
        }
        let _ = send.send(result);
    })
    .map_err(|e| e.to_string())?;
    // Once replacement is dispatched, retain update exclusion until it finishes.
    // Timing out the waiter would allow a second install to race that work.
    tauri::async_runtime::spawn_blocking(move || receive.recv().map_err(|e| e.to_string()))
        .await
        .map_err(|e| e.to_string())??
}

/// Settings has no dormant Mac WebView: create on demand, reuse while open.
fn show_settings(app: &tauri::AppHandle, page: Option<&str>) -> Result<(), String> {
    let initial_page = page.map(|page| {
        if page == "open" {
            "access"
        } else if page == "updates" {
            "settings"
        } else {
            page
        }
    });
    let window = if let Some(window) = app.get_webview_window("main") {
        window
    } else {
        let config = app
            .config()
            .app
            .windows
            .iter()
            .find(|window| window.label == "main")
            .ok_or("Settings window configuration missing")?;
        let mut config = config.clone();
        if let Some(page) = initial_page {
            config.url = tauri::WebviewUrl::App(format!("index.html?page={page}").into());
        }
        tauri::WebviewWindowBuilder::from_config(app, &config)
            .map_err(|error| error.to_string())?
            .build()
            .map_err(|error| error.to_string())?
    };
    // Only now: the loops look whether this window exists.
    state_poll::changed();
    window.show().map_err(|error| error.to_string())?;
    window.set_focus().map_err(|error| error.to_string())?;
    if let Some(page) = page {
        let _ = window.emit("tray-command", page);
    }
    Ok(())
}

fn main() {
    #[cfg(target_os = "linux")]
    if let Some(code) = linux::cli(&std::env::args_os().skip(1).collect::<Vec<_>>()) {
        std::process::exit(code);
    }
    #[cfg(target_os = "windows")]
    if let Some(code) = windows_cli::dispatch(&std::env::args_os().skip(1).collect::<Vec<_>>()) {
        std::process::exit(code);
    }
    let args: Vec<String> = std::env::args().skip(1).collect();
    #[cfg(target_os = "linux")]
    if args == ["--identity"] {
        println!(
            "{}",
            json!({"schema":"machine-control-desktop-identity/v0",
            "version":env!("CARGO_PKG_VERSION"), "sourceRevision":env!("MC_SOURCE_REVISION"),
            "platform":"linux", "arch":std::env::consts::ARCH, "purpose":env!("MC_DESKTOP_PURPOSE")})
        );
        return;
    }
    #[cfg(target_os = "linux")]
    if args.iter().any(|arg| arg == "--stop") {
        let filtered: Vec<_> = args
            .iter()
            .filter(|arg| arg.as_str() != "--stop")
            .cloned()
            .collect();
        if !restart::valid_launch_args(&filtered) {
            eprintln!("Invalid Stop arguments");
            std::process::exit(2);
        }
        match linux::stop_from_shortcut() {
            Ok(()) => std::process::exit(0),
            Err(error) => {
                eprintln!("{error}");
                std::process::exit(1);
            }
        }
    }
    #[cfg(target_os = "macos")]
    {
        let input = CString::new(serde_json::to_string(&args).unwrap()).unwrap();
        let mode = unsafe { mc_desktop_mode(input.as_ptr()) };
        if mode != 0 {
            std::process::exit(if mode > 0 { 0 } else { 1 });
        }
    }
    if !restart::valid_launch_args(&args) {
        eprintln!("Usage: macui [serve SOCKET | request SOCKET [JSON] | credential SOCKET LEASE | screen-capture-preflight]");
        std::process::exit(2);
    }
    #[cfg(target_os = "macos")]
    let socket = if let Some(index) = args.iter().position(|v| v == "serve") {
        args.get(index + 1).cloned().unwrap_or_default()
    } else {
        String::new()
    };
    #[cfg(target_os = "macos")]
    let socket = if socket.is_empty() {
        let account = unsafe { libc::getpwuid(libc::getuid()) };
        if account.is_null() {
            eprintln!("Local account home unavailable");
            std::process::exit(1);
        }
        let home = unsafe { CStr::from_ptr((*account).pw_dir) }.to_string_lossy();
        format!("{home}/Library/Application Support/MachineControl/control.sock")
    } else {
        socket
    };
    #[cfg(target_os = "macos")]
    let instance = match mac_instance::Instance::acquire(
        &socket,
        !args.iter().any(|arg| arg == "--background") || args.iter().any(|arg| arg == "--settings"),
    ) {
        Ok(mac_instance::Acquisition::Primary(instance)) => instance,
        Ok(mac_instance::Acquisition::Forwarded) => return,
        Err(error) => {
            eprintln!("{error}");
            std::process::exit(1);
        }
    };
    let builder = tauri::Builder::default();
    #[cfg(target_os = "windows")]
    let builder = builder.plugin(tauri_plugin_autostart::init(
        tauri_plugin_autostart::MacosLauncher::LaunchAgent,
        Some(vec!["--background"]),
    ));
    #[cfg(not(target_os = "macos"))]
    let builder = builder.plugin(tauri_plugin_single_instance::init(|app, args, _| {
        if args.iter().any(|arg| arg == "--background")
            && !args.iter().any(|arg| arg == "--settings")
        {
            return;
        }
        let _ = show_settings(app, None);
    }));
    builder
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![
            operator_command,
            check_update,
            install_update,
            restart_application
        ])
        .setup(move |app| {
            diagnostics::start();
            recovery::started();
            #[cfg(target_os = "macos")]
            {
                let cli = app.path().resource_dir()?.join("mc-cli");
                let guard = cli.join("protect-cli.py");
                if guard.is_file()
                    && !std::process::Command::new(cli.join("python/bin/python3"))
                        .args(["-I", "-B"])
                        .arg(guard)
                        .status()?
                        .success()
                {
                    return Err("Could not protect the installed Python payload".into());
                }
            }
            #[cfg(target_os = "linux")]
            {
                let handle = app.handle().clone();
                let launch = args.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    let result = linux::start(&handle)
                        .and_then(|_| linux::command(json!({"method":"state", "fresh":true})));
                    match result {
                        Ok(state) => {
                            if launch.iter().any(|arg| arg == "--settings")
                                || (state["state"]["presentation"]["profile"] == "personal"
                                    && !launch.iter().any(|arg| arg == "--background"))
                            {
                                let ui = handle.clone();
                                let _ = handle.run_on_main_thread(move || {
                                    let _ = show_settings(&ui, None);
                                });
                            }
                        }
                        Err(error) => {
                            // Keep the app: the supervisor restarts the
                            // resident with backoff. An interactive launch
                            // shows Settings, which reports it as unavailable.
                            eprintln!("{error}");
                            diagnostics::record("resident.unavailable");
                            linux::recover();
                            if !launch.iter().any(|arg| arg == "--background") {
                                let ui = handle.clone();
                                let _ = handle.run_on_main_thread(move || {
                                    let _ = show_settings(&ui, None);
                                });
                            }
                        }
                    }
                });
            }
            #[cfg(target_os = "windows")]
            {
                windows::start(app.handle()).map_err(std::io::Error::other)?;
                if args == ["--background"] {
                    if let Some(window) = app.get_webview_window("main") {
                        window.hide()?;
                    }
                }
            }
            #[cfg(target_os = "macos")]
            {
                let path = CString::new(socket.clone())?;
                unsafe { mc_desktop_on_change(state_poll::resident_changed) };
                let start = decode(unsafe { mc_desktop_start(path.as_ptr()) })
                    .map_err(std::io::Error::other)?;
                if start["ok"] != true {
                    return Err(std::io::Error::other(
                        start["error"]
                            .as_str()
                            .unwrap_or("Resident could not start"),
                    )
                    .into());
                }
                let operator = app.handle().clone();
                app.manage(instance.start(move || {
                    let Ok(permit) = native_queue::Permit::acquire() else {
                        return false;
                    };
                    let (send, receive) = std::sync::mpsc::channel();
                    let cancelled = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
                    let guard = cancelled.clone();
                    let ui = operator.clone();
                    if operator
                        .run_on_main_thread(move || {
                            let _permit = permit;
                            if !guard.load(std::sync::atomic::Ordering::Acquire) {
                                let _ = send.send(show_settings(&ui, Some("settings")).is_ok());
                            }
                        })
                        .is_err()
                    {
                        return false;
                    }
                    match receive.recv_timeout(std::time::Duration::from_secs(3)) {
                        Ok(result) => result,
                        Err(_) => {
                            cancelled.store(true, std::sync::atomic::Ordering::Release);
                            false
                        }
                    }
                }));
                if args.iter().any(|arg| arg == "--settings")
                    || (start["presentation"]["profile"] == "personal"
                        && !args.iter().any(|arg| arg == "--background"))
                {
                    show_settings(app.handle(), None).map_err(std::io::Error::other)?;
                }
            }
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);
            let handle = app.handle().clone();
            std::thread::spawn(move || {
                let mut previous_pending = String::new();
                let mut pace = state_poll::Pace::default();
                let mut fast = true;
                loop {
                    pace.report(fast);
                    pace.wait(fast);
                    // Any poll that ends early is retried after a second.
                    fast = true;
                    let ticket = recovery::ticket();
                    let (send, receive) = std::sync::mpsc::channel();
                    if schedule_native(&handle, move || {
                        let _ = send.send(native_command(json!({"method":"state"})));
                    })
                    .is_err()
                    {
                        break;
                    }
                    let Ok(Ok(value)) = receive.recv() else {
                        continue;
                    };
                    // A skipped poll carries no state; keep the last status.
                    if value["busy"] == true {
                        continue;
                    }
                    #[cfg(target_os = "macos")]
                    if value["state"]["browser"]["runtimeLost"] == true {
                        // Checked before observing: this state already shows
                        // access off, and the last observation is restored.
                        recovery::restart_after_policy_loss(&handle);
                        continue;
                    }
                    recovery::observe(&value["state"], ticket);
                    if !updates::is_installing() && recovery::ticket() == ticket {
                        if let Some(surfaces) =
                            value["state"]["accessPolicy"]["startup"]["pending"].as_array()
                        {
                            for surface in surfaces {
                                if recovery::ticket() != ticket {
                                    break;
                                }
                                let _ = native_blocking(
                                    &handle,
                                    json!({"method":"access_startup_restore", "surface":surface}),
                                );
                            }
                        }
                    }
                    let pending = value["state"]["pending"]["id"]
                        .as_str()
                        .unwrap_or("")
                        .to_owned();
                    let active = !value["state"]["deployment"]["grant"].is_null()
                        || value["state"]["accessPolicy"]["surfaces"]
                            .as_object()
                            .is_some_and(|surfaces| {
                                surfaces.values().any(|surface| {
                                    surface["mode"].as_str().is_some_and(|mode| mode != "off")
                                        && surface["expired"] != true
                                })
                            });
                    let standing =
                        value["state"]["deployment"]["policy"]["grantMode"] == "standing";
                    let show = !pending.is_empty() && pending != previous_pending;
                    #[cfg(any(target_os = "macos", target_os = "windows", target_os = "linux"))]
                    let has_pending = !pending.is_empty();
                    fast = state_poll::needs_fast(
                        &value["state"],
                        handle.get_webview_window("main").is_some(),
                    );
                    previous_pending = pending;
                    let ui = handle.clone();
                    let _ = handle.run_on_main_thread(move || {
                        if let Some(tray) = ui.tray_by_id("control") {
                            let requests = value["state"]["admission"]["requests"].as_array();
                            let running_desktop = requests.is_some_and(|rows| {
                                rows.iter().any(|row| {
                                    row["state"] == "active"
                                        && row["surfaces"].as_array().is_some_and(|surfaces| {
                                            surfaces.iter().any(|surface| surface == "desktop")
                                        })
                                })
                            });
                            let running = requests.is_some_and(|rows| {
                                rows.iter().any(|row| row["state"] == "active")
                            });
                            let asking = requests.is_some_and(|rows| {
                                rows.iter()
                                    .any(|row| row["state"] == "waiting_for_approval")
                            });
                            let starting = requests.is_some_and(|rows| {
                                rows.iter().any(|row| {
                                    row["state"] == "announcing" || row["state"] == "offered"
                                })
                            });
                            let yielded = requests.is_some_and(|rows| {
                                rows.iter().any(|row| {
                                    row["state"] == "paused"
                                        && row["blockingReasons"].as_array().is_some_and(
                                            |reasons| {
                                                reasons
                                                    .iter()
                                                    .any(|reason| reason == "physical_takeover")
                                            },
                                        )
                                })
                            });
                            let status = if running_desktop {
                                "Desktop active"
                            } else if running {
                                "Browser active"
                            } else if asking {
                                "Approval needed"
                            } else if starting {
                                "Starting"
                            } else if yielded {
                                "Yielded to you"
                            } else if active || standing {
                                "Access on"
                            } else {
                                "Access off"
                            };
                            let _ = tray.set_tooltip(Some(format!("Machine Control — {status}")));
                            #[cfg(any(
                                target_os = "macos",
                                target_os = "windows",
                                target_os = "linux"
                            ))]
                            {
                                let _ = tray.set_visible(
                                    value["state"]["presentation"]["profile"] != "appliance"
                                        || standing
                                        || active
                                        || has_pending
                                        || ui.get_webview_window("main").is_some(),
                                );
                                #[cfg(target_os = "macos")]
                                let _ = tray.set_title(Some(status));
                            }
                        }
                        #[cfg(any(
                            target_os = "macos",
                            target_os = "windows",
                            target_os = "linux"
                        ))]
                        let _ = show;
                    });
                }
            });
            let open = MenuItem::with_id(app, "open", "Open Machine Control", true, None::<&str>)?;
            let settings = MenuItem::with_id(app, "settings", "Settings…", true, None::<&str>)?;
            let updates =
                MenuItem::with_id(app, "updates", "Check for Updates…", true, None::<&str>)?;
            let stop = MenuItem::with_id(app, "stop", "Stop access", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit Machine Control", true, None::<&str>)?;
            let separator = PredefinedMenuItem::separator(app)?;
            let menu =
                Menu::with_items(app, &[&open, &settings, &updates, &separator, &stop, &quit])?;
            TrayIconBuilder::with_id("control")
                .icon(app.default_window_icon().unwrap().clone())
                .tooltip("Machine Control")
                .menu(&menu)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" | "settings" | "updates" => {
                        if event.id.as_ref() == "updates" {
                            let _ = updates::check(app, "manual");
                        }
                        let _ = show_settings(app, Some(event.id.as_ref()));
                    }
                    "stop" => {
                        recovery::person_acted();
                        #[cfg(target_os = "linux")]
                        tauri::async_runtime::spawn_blocking(|| {
                            let _ = linux::stop_from_shortcut();
                        });
                        #[cfg(not(target_os = "linux"))]
                        let _ = native_command(json!({"method":"stop"}));
                    }
                    "quit" => {
                        #[cfg(any(target_os = "linux", target_os = "windows"))]
                        {
                            let handle = app.clone();
                            tauri::async_runtime::spawn_blocking(move || {
                                let _ = native_command(json!({"method":"prepare_exit"}));
                                #[cfg(target_os = "linux")]
                                linux::shutdown();
                                #[cfg(target_os = "windows")]
                                windows::shutdown();
                                handle.exit(0);
                            });
                        }
                        #[cfg(not(any(target_os = "linux", target_os = "windows")))]
                        {
                            let _ = native_command(json!({"method":"prepare_exit"}));
                            #[cfg(target_os = "windows")]
                            windows::shutdown();
                            app.exit(0);
                        }
                    }
                    _ => {}
                })
                .build(app)?;
            updates::start(app.handle(), updates);
            update_resume::resume(app.handle().clone());
            Ok(())
        })
        .on_window_event(|window, event| {
            if matches!(event, tauri::WindowEvent::Destroyed) && window.label() == "main" {
                state_poll::changed();
            }
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                #[cfg(any(target_os = "macos", target_os = "windows", target_os = "linux"))]
                if window.label() == "main" {
                    // Allow destruction: closing Settings leaves the runtime running.
                    return;
                }
                api.prevent_close();
                let _ = window.hide();
                if window.label() == "control-notice" {
                    let app = window.app_handle().clone();
                    let _ = schedule_native(&app, || {
                        let _ = native_command(json!({"method":"defer_control"}));
                    });
                }
            }
        })
        .build({
            #[cfg(target_os = "windows")]
            {
                let mut context = tauri::generate_context!();
                let instance = windows::instance();
                if instance != "desktop" {
                    context
                        .config_mut()
                        .identifier
                        .push_str(&format!(".{instance}"));
                }
                context
            }
            #[cfg(target_os = "linux")]
            {
                let mut context = tauri::generate_context!();
                let instance = linux::instance();
                if instance != "desktop" {
                    context
                        .config_mut()
                        .identifier
                        .push_str(&format!(".{instance}"));
                }
                context
            }
            #[cfg(not(any(target_os = "windows", target_os = "linux")))]
            tauri::generate_context!()
        })
        .expect("Machine Control could not start")
        .run(|_, event| {
            // Wry asks to exit when its final window is destroyed, even with
            // a live tray. Mac Settings is disposable; only explicit exits
            // (with a code) may end the resident.
            #[cfg(any(target_os = "macos", target_os = "windows", target_os = "linux"))]
            if let tauri::RunEvent::ExitRequested {
                code: None, api, ..
            } = &event
            {
                api.prevent_exit();
                return;
            }
            // The native application menu and Cmd-Q bypass the tray handler.
            // Finish volatile control while the event loop and native broker
            // still exist, preserving only the operator's durable choices.
            #[cfg(target_os = "macos")]
            if matches!(event, tauri::RunEvent::ExitRequested { .. }) {
                let _ = native_command(json!({"method":"prepare_exit"}));
            }
            #[cfg(target_os = "macos")]
            if matches!(event, tauri::RunEvent::Exit) {
                let _ = native_command(json!({"method":"finish_exit"}));
            }
            if matches!(event, tauri::RunEvent::Exit) {
                diagnostics::record("supervisor.stop");
            }
            #[cfg(target_os = "windows")]
            if matches!(event, tauri::RunEvent::Exit) {
                windows::shutdown();
            }
            #[cfg(target_os = "linux")]
            if matches!(event, tauri::RunEvent::Exit) {
                linux::shutdown();
            }
            #[cfg(not(any(target_os = "windows", target_os = "linux")))]
            let _ = event;
        });
}

#[cfg(all(test, target_os = "macos"))]
mod framework_loading_tests {
    #[test]
    fn test_binary_loads_framework_from_cargo_out_dir() {
        // Cargo may execute test artifacts from OUT_DIR instead of deps/.
        // Exercise dyld there without inheriting Cargo's library search paths.
        let binary = std::path::Path::new(env!("OUT_DIR"))
            .join(format!("framework-load-test-{}", std::process::id()));
        std::fs::copy(std::env::current_exe().unwrap(), &binary).unwrap();
        let result = std::process::Command::new(&binary)
            .args(["--list"])
            .current_dir(std::env::temp_dir())
            .env_remove("DYLD_LIBRARY_PATH")
            .env_remove("DYLD_FRAMEWORK_PATH")
            .env_remove("DYLD_FALLBACK_LIBRARY_PATH")
            .env_remove("DYLD_FALLBACK_FRAMEWORK_PATH")
            .output();
        std::fs::remove_file(binary).unwrap();
        let output = result.unwrap();
        assert!(
            output.status.success(),
            "test executable could not load its framework: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(String::from_utf8_lossy(&output.stdout)
            .contains("test_binary_loads_framework_from_cargo_out_dir: test"));
    }
}
