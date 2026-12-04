//! Mini Hivo Desktop host.
//!
//! The Python service is the sole owner of SQLite; this crate only supervises it, guards
//! credentials and exposes a small, allow-listed command surface to the webview.

pub mod supervisor;
pub mod vault;

use std::{
    collections::BTreeMap,
    net::Ipv4Addr,
    path::{Path, PathBuf},
    sync::{Arc, Condvar, Mutex},
    thread,
    time::Duration,
};

use serde::Serialize;
use tauri::{Manager, RunEvent, State};
use tauri_plugin_dialog::DialogExt;
use url::{Host, Url};

use supervisor::{LaunchConfig, RuntimeConnection, Supervisor, STARTUP_TIMEOUT};
use vault::Vault;

const MAX_TARGET_LEN: usize = 2048;

/// Extensions that would execute code or run an installer when shell-opened.
const BLOCKED_EXTENSIONS: &[&str] = &[
    "appref-ms", "application", "bat", "chm", "cmd", "com", "cpl", "dll", "gadget", "hta", "inf", "jar", "js", "jse",
    "lnk", "msc", "msi", "msp", "pif", "ps1", "ps1xml", "psm1", "reg", "scf", "scr", "sys", "url", "vbe", "vbs",
    "ws", "wsc", "wsf", "wsh", "exe", "py", "pyw", "sh",
];

// ------------------------------------------------------------------ runtime slot

enum Slot {
    Starting,
    Ready(Supervisor),
    Failed(String),
    Closed,
}

pub struct Runtime {
    slot: Mutex<Slot>,
    changed: Condvar,
}

impl Runtime {
    pub fn new() -> Self {
        Self { slot: Mutex::new(Slot::Starting), changed: Condvar::new() }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Slot> {
        self.slot.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Publishes the startup result. A supervisor that finishes after shutdown is dropped (and reaped).
    pub fn finish(&self, result: Result<Supervisor, String>) {
        let mut slot = self.lock();
        if !matches!(*slot, Slot::Starting) {
            return;
        }
        *slot = match result {
            Ok(supervisor) => Slot::Ready(supervisor),
            Err(message) => Slot::Failed(message),
        };
        self.changed.notify_all();
    }

    pub fn try_connection(&self) -> Option<RuntimeConnection> {
        match &*self.lock() {
            Slot::Ready(s) => Some(s.connection().clone()),
            _ => None,
        }
    }

    pub fn wait_ready(&self, timeout: Duration) -> Result<RuntimeConnection, String> {
        let guard = self.lock();
        let (guard, _) = self
            .changed
            .wait_timeout_while(guard, timeout, |slot| matches!(slot, Slot::Starting))
            .unwrap_or_else(|e| e.into_inner());
        match &*guard {
            Slot::Ready(s) => Ok(s.connection().clone()),
            Slot::Failed(m) => Err(format!("Python service failed to start: {m}")),
            Slot::Starting => Err("Python service is still starting".to_owned()),
            Slot::Closed => Err("Python service has been shut down".to_owned()),
        }
    }

    pub fn shutdown(&self) {
        let previous = std::mem::replace(&mut *self.lock(), Slot::Closed);
        self.changed.notify_all();
        if let Slot::Ready(mut supervisor) = previous {
            supervisor.shutdown();
        }
    }
}

impl Default for Runtime {
    fn default() -> Self {
        Self::new()
    }
}

pub struct AppState {
    runtime: Arc<Runtime>,
    vault: Arc<Vault>,
    workspaces: Mutex<Vec<PathBuf>>,
}

// ------------------------------------------------------------------ open_external_safe guard

#[derive(Debug, PartialEq, Eq)]
pub enum OpenTarget {
    Url(String),
    Path(PathBuf),
}

pub fn validate_url(raw: &str) -> Result<String, String> {
    if raw.len() > MAX_TARGET_LEN || raw.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return Err("URL is too long or contains whitespace/control characters".into());
    }
    let url = Url::parse(raw).map_err(|_| "invalid URL".to_owned())?;
    if !url.username().is_empty() || url.password().is_some() {
        return Err("URLs with embedded credentials are not allowed".into());
    }
    match (url.scheme(), url.host()) {
        ("https", Some(_)) => {}
        ("http", Some(Host::Ipv4(ip))) if ip == Ipv4Addr::LOCALHOST => {}
        ("http", _) => return Err("plain http is only allowed for 127.0.0.1".into()),
        _ => return Err("only https:// and http://127.0.0.1 URLs can be opened".into()),
    }
    Ok(url.into())
}

fn has_url_scheme(target: &str) -> bool {
    match target.split_once(':') {
        // A single letter is a Windows drive prefix, not a scheme.
        Some((scheme, _)) => {
            scheme.len() > 1
                && scheme.starts_with(|c: char| c.is_ascii_alphabetic())
                && scheme.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '.' | '-'))
        }
        None => false,
    }
}

fn is_within(path: &Path, roots: &[PathBuf]) -> bool {
    roots.iter().any(|root| path.starts_with(root))
}

pub fn classify_target(target: &str, approved_roots: &[PathBuf]) -> Result<OpenTarget, String> {
    if target.is_empty() || target.len() > MAX_TARGET_LEN || target.chars().any(|c| c.is_control()) {
        return Err("invalid target".into());
    }
    let lower = target.to_ascii_lowercase();
    if lower.starts_with("http://") || lower.starts_with("https://") {
        return validate_url(target).map(OpenTarget::Url);
    }
    if has_url_scheme(target) {
        return Err("unsupported URL scheme".into());
    }

    let path = Path::new(target);
    if !path.is_absolute() {
        return Err("path must be absolute".into());
    }
    if cfg!(windows) && has_stream_separator(target) {
        return Err("alternate data stream paths cannot be opened".into());
    }
    let canonical = path.canonicalize().map_err(|_| "path does not exist".to_owned())?;
    if !is_within(&canonical, approved_roots) {
        return Err("path is outside the approved workspace folders".into());
    }
    let ext = canonical.extension().and_then(|e| e.to_str()).map(str::to_ascii_lowercase);
    if ext.as_deref() == Some("app") {
        return Err("application bundles cannot be opened".into());
    }
    if canonical.is_file() {
        match ext {
            Some(ext) if !BLOCKED_EXTENSIONS.contains(&ext.as_str()) => {}
            _ => return Err("executable or extensionless files cannot be opened".into()),
        }
    } else if !canonical.is_dir() {
        return Err("only files and folders can be opened".into());
    }
    Ok(OpenTarget::Path(canonical))
}

/// A colon anywhere after the drive prefix names an NTFS alternate data stream.
fn has_stream_separator(target: &str) -> bool {
    let rest = target.strip_prefix(r"\\?\").unwrap_or(target);
    let rest = match rest.as_bytes() {
        [drive, b':', ..] if drive.is_ascii_alphabetic() => &rest[2..],
        _ => rest,
    };
    rest.contains(':')
}

fn display_path(path: &Path) -> String {
    let text = path.to_string_lossy();
    if let Some(rest) = text.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{rest}")
    } else if let Some(rest) = text.strip_prefix(r"\\?\") {
        rest.to_owned()
    } else {
        text.into_owned()
    }
}

#[cfg(windows)]
fn shell_open(target: &str) -> Result<(), String> {
    use std::{os::windows::ffi::OsStrExt, ptr};
    use windows_sys::Win32::UI::{Shell::ShellExecuteW, WindowsAndMessaging::SW_SHOWNORMAL};

    let wide = |s: &str| std::ffi::OsStr::new(s).encode_wide().chain(Some(0)).collect::<Vec<u16>>();
    let (verb, file) = (wide("open"), wide(target));
    // ShellExecuteW is called with the already validated target as a single file argument (no shell parsing).
    let result = unsafe { ShellExecuteW(ptr::null_mut(), verb.as_ptr(), file.as_ptr(), ptr::null(), ptr::null(), SW_SHOWNORMAL) };
    if (result as isize) > 32 {
        Ok(())
    } else {
        Err("the operating system could not open the target".into())
    }
}

#[cfg(not(windows))]
fn shell_open(target: &str) -> Result<(), String> {
    let opener = if cfg!(target_os = "macos") { "open" } else { "xdg-open" };
    std::process::Command::new(opener)
        .arg(target)
        .spawn()
        .map(|_| ())
        .map_err(|e| format!("cannot launch {opener}: {e}"))
}

// ------------------------------------------------------------------ commands

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SecretUpdate {
    provider: String,
    configured: bool,
    /// Whether the running service has acknowledged the change; stored keys are re-pushed at startup.
    synced: bool,
}

type SharedVault = Arc<Vault>;
type SharedRuntime = Arc<Runtime>;

async fn blocking<T: Send + 'static>(job: impl FnOnce() -> Result<T, String> + Send + 'static) -> Result<T, String> {
    tauri::async_runtime::spawn_blocking(job).await.map_err(|e| e.to_string())?
}

#[tauri::command]
async fn get_runtime_connection(state: State<'_, AppState>) -> Result<RuntimeConnection, String> {
    let runtime: SharedRuntime = state.runtime.clone();
    blocking(move || runtime.wait_ready(STARTUP_TIMEOUT + Duration::from_secs(5))).await
}

#[tauri::command]
async fn pick_workspace_folder(app: tauri::AppHandle, state: State<'_, AppState>) -> Result<Option<String>, String> {
    let Some(picked) = app.dialog().file().blocking_pick_folder() else {
        return Ok(None);
    };
    let path = picked.into_path().map_err(|e| e.to_string())?;
    let canonical = path.canonicalize().map_err(|e| format!("cannot access the selected folder: {e}"))?;
    if !canonical.is_dir() {
        return Err("selection is not a folder".into());
    }
    let mut roots = state.workspaces.lock().unwrap_or_else(|e| e.into_inner());
    if !roots.contains(&canonical) {
        roots.push(canonical.clone());
    }
    Ok(Some(display_path(&canonical)))
}

#[tauri::command]
async fn save_provider_secret(provider: String, api_key: String, state: State<'_, AppState>) -> Result<SecretUpdate, String> {
    let (vault, runtime): (SharedVault, SharedRuntime) = (state.vault.clone(), state.runtime.clone());
    blocking(move || {
        vault.save(&provider, &api_key)?;
        let synced = runtime
            .try_connection()
            .map(|conn| vault::push_secret(&conn, &provider, &api_key).is_ok())
            .unwrap_or(false);
        Ok(SecretUpdate { provider, configured: true, synced })
    })
    .await
}

#[tauri::command]
async fn get_provider_secret_status(state: State<'_, AppState>) -> Result<BTreeMap<String, bool>, String> {
    let vault: SharedVault = state.vault.clone();
    blocking(move || vault.status()).await
}

#[tauri::command]
async fn delete_provider_secret(provider: String, state: State<'_, AppState>) -> Result<SecretUpdate, String> {
    let (vault, runtime): (SharedVault, SharedRuntime) = (state.vault.clone(), state.runtime.clone());
    blocking(move || {
        vault.delete(&provider)?;
        let synced = runtime
            .try_connection()
            .map(|conn| vault::push_delete(&conn, &provider).is_ok())
            .unwrap_or(false);
        Ok(SecretUpdate { provider, configured: false, synced })
    })
    .await
}

#[tauri::command]
async fn open_external_safe(target: String, state: State<'_, AppState>) -> Result<(), String> {
    let roots = state.workspaces.lock().unwrap_or_else(|e| e.into_inner()).clone();
    let opened = match classify_target(&target, &roots)? {
        OpenTarget::Url(url) => url,
        OpenTarget::Path(path) => display_path(&path),
    };
    blocking(move || shell_open(&opened)).await
}

// ------------------------------------------------------------------ app entry

fn start_service(app: &tauri::App) -> Result<AppState, Box<dyn std::error::Error>> {
    let base_dir = Vault::base_dir()?;
    let vault: SharedVault = Arc::new(Vault::new(base_dir.join("vault.bin")));
    let runtime: SharedRuntime = Arc::new(Runtime::new());
    let config = LaunchConfig::resolve(app.path().resource_dir().ok().as_deref(), &base_dir);

    let (thread_runtime, thread_vault) = (runtime.clone(), vault.clone());
    thread::Builder::new().name("service-startup".into()).spawn(move || {
        let result = Supervisor::start(&config, STARTUP_TIMEOUT);
        // Sync stored keys before publishing, so a caller that sees the connection also sees its secrets.
        if let Ok(supervisor) = &result {
            if let Err(err) = vault::push_all(&thread_vault, supervisor.connection()) {
                eprintln!("could not provision provider keys to the service: {err}");
            }
        }
        thread_runtime.finish(result);
    })?;
    Ok(AppState { runtime, vault, workspaces: Mutex::new(Vec::new()) })
}

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .setup(|app| {
            let state = start_service(app)?;
            app.manage(state);
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_runtime_connection,
            pick_workspace_folder,
            save_provider_secret,
            get_provider_secret_status,
            delete_provider_secret,
            open_external_safe,
        ])
        .build(tauri::generate_context!())
        .expect("error while building Mini Hivo Desktop");

    app.run(|handle, event| {
        if let RunEvent::Exit = event {
            if let Some(state) = handle.try_state::<AppState>() {
                state.runtime.shutdown();
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn scratch(name: &str) -> PathBuf {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("target").join("test-scratch").join(name);
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir.canonicalize().unwrap()
    }

    #[test]
    fn urls_allow_https_and_loopback_http_only() {
        for ok in ["https://example.com/docs?q=1", "http://127.0.0.1:8080/api/health", "http://127.0.0.1/", "HTTPS://Example.com"] {
            assert!(matches!(classify_target(ok, &[]), Ok(OpenTarget::Url(_))), "{ok}");
        }
        for bad in [
            "http://example.com",
            "http://localhost:3000",
            "http://127.0.0.1.evil.com/",
            "http://[::1]:8080/",
            "https://user:pw@example.com/",
            "https://127.0.0.1@evil.com/",
            "https://exa mple.com",
            "https://example.com/\npath",
            "https://",
            "file:///C:/Windows/System32/calc.exe",
            "javascript:alert(1)",
            "ms-msdt:/id PCWDiagnostic",
            "ftp://example.com/",
            "cmd /C start calc",
            "",
        ] {
            assert!(classify_target(bad, &[]).is_err(), "{bad:?} must be rejected");
        }
    }

    #[test]
    fn paths_must_exist_inside_an_approved_workspace() {
        let root = scratch("open-root");
        let sibling = scratch("open-root-sibling");
        fs::create_dir_all(root.join("sub")).unwrap();
        fs::write(root.join("sub").join("notes.txt"), "hi").unwrap();
        fs::write(root.join("run.exe"), "MZ").unwrap();
        fs::write(root.join("script.PS1"), "x").unwrap();
        fs::write(root.join("noext"), "x").unwrap();
        fs::write(root.join("tool.py"), "x").unwrap();
        fs::write(root.join("setup.sh"), "x").unwrap();
        fs::create_dir_all(root.join("Mini.app")).unwrap();
        fs::write(sibling.join("secret.txt"), "x").unwrap();
        let roots = vec![root.clone()];

        let file = root.join("sub").join("notes.txt");
        assert_eq!(classify_target(file.to_str().unwrap(), &roots), Ok(OpenTarget::Path(file.clone())));
        assert!(matches!(classify_target(root.join("sub").to_str().unwrap(), &roots), Ok(OpenTarget::Path(_))));

        let traversal = root.join("sub").join("..").join("..").join("open-root-sibling").join("secret.txt");
        for (bad, why) in [
            (sibling.join("secret.txt"), "outside root"),
            (traversal, "dot-dot traversal"),
            (root.join("missing.txt"), "nonexistent"),
            (root.join("run.exe"), "executable"),
            (root.join("script.PS1"), "script"),
            (root.join("noext"), "extensionless"),
            (root.join("tool.py"), "python script"),
            (root.join("setup.sh"), "shell script"),
            (root.join("Mini.app"), "application bundle"),
        ] {
            assert!(classify_target(bad.to_str().unwrap(), &roots).is_err(), "{why}");
        }
        if cfg!(windows) {
            let stream = format!("{}:evil.exe", file.to_str().unwrap());
            assert!(classify_target(&stream, &roots).is_err(), "alternate data stream");
        }
        assert!(classify_target(file.to_str().unwrap(), &[]).is_err(), "no approved roots");
        assert!(classify_target("notes.txt", &roots).is_err(), "relative path");
    }

    #[test]
    fn display_path_strips_verbatim_prefix() {
        assert_eq!(display_path(Path::new(r"\\?\C:\work\proj")), r"C:\work\proj");
        assert_eq!(display_path(Path::new(r"\\?\UNC\srv\share\p")), r"\\srv\share\p");
        assert_eq!(display_path(Path::new("/usr/bin")), "/usr/bin");
    }

    #[test]
    fn runtime_slot_reports_failure_timeout_and_shutdown() {
        let runtime = Runtime::new();
        assert!(runtime.wait_ready(Duration::from_millis(20)).unwrap_err().contains("still starting"));
        runtime.finish(Err("boom".into()));
        assert!(runtime.wait_ready(Duration::from_millis(20)).unwrap_err().contains("boom"));
        assert!(runtime.try_connection().is_none());
        runtime.shutdown();
        assert!(runtime.wait_ready(Duration::from_millis(20)).unwrap_err().contains("shut down"));
    }
}
