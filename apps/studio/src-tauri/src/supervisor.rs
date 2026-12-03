//! Spawns and supervises the local Python service (the sole owner of SQLite).
//!
//! The child is placed in a Win32 Job Object with `KILL_ON_JOB_CLOSE`, so the service tree dies
//! with the host even if the host is killed. The service reports `HandshakeInfo` through a file;
//! the host validates it and confirms `GET /api/health` with the per-run auth token.

use std::{
    ffi::OsString,
    fmt, fs,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};

use serde::{Deserialize, Serialize};

pub const PROTOCOL_VERSION: &str = "1.0.0";
pub const AUTH_HEADER: &str = "x-hivo-auth-token";
pub const STARTUP_TIMEOUT: Duration = Duration::from_secs(30);
const POLL_INTERVAL: Duration = Duration::from_millis(50);
const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);
const SERVICE_MODULE: &str = "hivo.desktop.http_server";

/// What the webview may know about the service. `Debug` hides the token.
#[derive(Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeConnection {
    pub base_url: String,
    pub auth_token: String,
    pub protocol_version: String,
    pub pid: u32,
}

impl fmt::Debug for RuntimeConnection {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RuntimeConnection")
            .field("base_url", &self.base_url)
            .field("auth_token", &"<redacted>")
            .field("protocol_version", &self.protocol_version)
            .field("pid", &self.pid)
            .finish()
    }
}

/// Mirror of `hivo.desktop.protocol.HandshakeInfo` (snake_case wire keys).
#[derive(Clone, Deserialize)]
pub struct HandshakeInfo {
    pub protocol_version: String,
    pub port: i64,
    pub pid: i64,
    pub started_at: String,
    pub auth_token: String,
}

impl fmt::Debug for HandshakeInfo {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HandshakeInfo")
            .field("protocol_version", &self.protocol_version)
            .field("port", &self.port)
            .field("pid", &self.pid)
            .field("started_at", &self.started_at)
            .field("auth_token", &"<redacted>")
            .finish()
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum HandshakeError {
    /// Not (yet) valid JSON of the expected shape; the file may be partially written.
    Malformed(String),
    /// Well-formed but violates the protocol; retrying cannot help.
    Invalid(String),
}

impl fmt::Display for HandshakeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Malformed(m) => write!(f, "malformed handshake: {m}"),
            Self::Invalid(m) => write!(f, "invalid handshake: {m}"),
        }
    }
}

impl HandshakeInfo {
    pub fn parse(text: &str) -> Result<Self, HandshakeError> {
        let info: Self = serde_json::from_str(text).map_err(|e| HandshakeError::Malformed(e.to_string()))?;
        info.validate()?;
        Ok(info)
    }

    pub fn validate(&self) -> Result<(), HandshakeError> {
        let invalid = |m: &str| Err(HandshakeError::Invalid(m.to_owned()));
        if self.protocol_version != PROTOCOL_VERSION {
            return invalid(&format!("unsupported protocol_version; expected {PROTOCOL_VERSION}"));
        }
        if !(1..=65535).contains(&self.port) {
            return invalid("port must be between 1 and 65535");
        }
        if !(1..=u32::MAX as i64).contains(&self.pid) {
            return invalid("pid must be positive");
        }
        if self.auth_token.trim().is_empty() || self.auth_token.chars().any(|c| c.is_control()) {
            return invalid("auth_token must be non-blank without control characters");
        }
        Ok(())
    }

    pub fn connection(&self) -> RuntimeConnection {
        RuntimeConnection {
            base_url: format!("http://127.0.0.1:{}", self.port),
            auth_token: self.auth_token.clone(),
            protocol_version: self.protocol_version.clone(),
            pid: self.pid as u32,
        }
    }
}

/// Performs an authenticated request against the loopback service; returns the HTTP status.
pub fn service_request(
    conn: &RuntimeConnection,
    method: &str,
    path: &str,
    body: Option<&serde_json::Value>,
) -> Result<u16, String> {
    let agent = ureq::AgentBuilder::new().timeout(REQUEST_TIMEOUT).redirects(0).build();
    let request = agent
        .request(method, &format!("{}{}", conn.base_url, path))
        .set(AUTH_HEADER, &conn.auth_token);
    let result = match body {
        Some(json) => request.send_json(json),
        None => request.call(),
    };
    match result {
        Ok(response) => Ok(response.status()),
        Err(ureq::Error::Status(code, _)) => Ok(code),
        Err(err) => Err(format!("service request failed: {}", err.kind())),
    }
}

pub fn check_health(conn: &RuntimeConnection) -> Result<(), String> {
    match service_request(conn, "GET", "/api/health", None)? {
        200 => Ok(()),
        code => Err(format!("health check returned HTTP {code}")),
    }
}

#[cfg(windows)]
mod job {
    use std::{ffi::c_void, io, mem, os::windows::io::AsRawHandle, process::Child, ptr};
    use windows_sys::Win32::{
        Foundation::{CloseHandle, HANDLE},
        System::JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
            SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        },
    };

    pub struct JobObject(HANDLE);

    // The handle is an owned kernel object usable from any thread.
    unsafe impl Send for JobObject {}
    unsafe impl Sync for JobObject {}

    impl JobObject {
        pub fn new_kill_on_close() -> io::Result<Self> {
            unsafe {
                let handle = CreateJobObjectW(ptr::null(), ptr::null());
                if handle == 0 as HANDLE {
                    return Err(io::Error::last_os_error());
                }
                let job = Self(handle);
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                let ok = SetInformationJobObject(
                    job.0,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const c_void,
                    mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                );
                if ok == 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(job)
            }
        }

        pub fn assign(&self, child: &Child) -> io::Result<()> {
            let ok = unsafe { AssignProcessToJobObject(self.0, child.as_raw_handle() as HANDLE) };
            if ok == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        }
    }

    impl Drop for JobObject {
        fn drop(&mut self) {
            unsafe { CloseHandle(self.0) };
        }
    }
}

/// A child process that is killed and reaped when dropped (and, on Windows, with its whole tree
/// when the Job Object closes).
pub struct ManagedChild {
    child: Child,
    #[cfg(windows)]
    job: Option<job::JobObject>,
}

impl ManagedChild {
    pub fn spawn(command: &mut Command) -> Result<Self, String> {
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        let child = command.spawn().map_err(|e| format!("failed to start service process: {e}"))?;
        #[allow(unused_mut)]
        let mut managed = Self {
            child,
            #[cfg(windows)]
            job: None,
        };
        #[cfg(windows)]
        {
            let job = job::JobObject::new_kill_on_close()
                .map_err(|e| format!("failed to create Job Object: {e}"))?;
            job.assign(&managed.child)
                .map_err(|e| format!("failed to assign service to Job Object: {e}"))?;
            managed.job = Some(job);
        }
        Ok(managed)
    }

    pub fn id(&self) -> u32 {
        self.child.id()
    }

    pub fn try_wait(&mut self) -> std::io::Result<Option<std::process::ExitStatus>> {
        self.child.try_wait()
    }

    pub fn terminate(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        #[cfg(windows)]
        {
            self.job = None; // closing the job reaps any descendants
        }
    }
}

impl Drop for ManagedChild {
    fn drop(&mut self) {
        self.terminate();
    }
}

/// How to launch the Python service.
#[derive(Debug, Clone)]
pub struct LaunchConfig {
    pub python: PathBuf,
    pub service_root: Option<PathBuf>,
    pub app_data_dir: PathBuf,
    pub log_path: PathBuf,
}

impl LaunchConfig {
    /// Resolution order for Python: `HIVO_PYTHON_EXE`, bundled runtime, system `python`.
    /// Service sources: `HIVO_SERVICE_ROOT`, bundled `service/`, then the source checkout.
    pub fn resolve(resource_dir: Option<&Path>, base_dir: &Path) -> Self {
        let env_path = |key: &str| std::env::var_os(key).filter(|v| !v.is_empty()).map(PathBuf::from);
        // Tauri installers place resources at the root; the portable release bundle keeps them under `resources/`.
        let bundled = |rel: &str| {
            resource_dir.and_then(|d| [d.join(rel), d.join("resources").join(rel)].into_iter().find(|p| p.exists()))
        };

        let python = env_path("HIVO_PYTHON_EXE")
            .or_else(|| bundled("python/python.exe"))
            .unwrap_or_else(|| PathBuf::from("python"));

        let checkout = Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join("..").join("..");
        let service_root = env_path("HIVO_SERVICE_ROOT")
            .or_else(|| bundled("service").filter(|p| p.join("hivo").is_dir()))
            .or_else(|| checkout.join("hivo").is_dir().then_some(checkout));

        Self {
            python,
            service_root,
            app_data_dir: env_path("HIVO_APP_DATA_DIR").unwrap_or_else(|| base_dir.join("data")),
            log_path: base_dir.join("logs").join("service.log"),
        }
    }

    pub fn service_args(&self, handshake_file: &Path) -> Vec<OsString> {
        vec![
            "-m".into(),
            SERVICE_MODULE.into(),
            "--host".into(),
            "127.0.0.1".into(),
            "--port".into(),
            "0".into(),
            "--handshake-file".into(),
            handshake_file.into(),
            "--app-data-dir".into(),
            self.app_data_dir.clone().into(),
        ]
    }

    pub fn command(&self, handshake_file: &Path) -> Result<Command, String> {
        for dir in [&self.app_data_dir, self.log_path.parent().unwrap_or(Path::new("."))] {
            fs::create_dir_all(dir).map_err(|e| format!("cannot create {}: {e}", dir.display()))?;
        }
        let log = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.log_path)
            .map_err(|e| format!("cannot open service log: {e}"))?;
        let mut command = Command::new(&self.python);
        command
            .args(self.service_args(handshake_file))
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::from(log));
        if let Some(root) = &self.service_root {
            command.current_dir(root).env("PYTHONPATH", root);
        }
        Ok(command)
    }
}

/// Environment variable naming the handshake file an external harness (e.g. `launch_studio.py`)
/// shares with the host.
pub const HANDSHAKE_ENV: &str = "HIVO_STUDIO_HANDSHAKE_FILE";

/// A private, uniquely named directory for a standalone launch's handshake file; removed on drop.
struct PrivateRunDir(PathBuf);

impl PrivateRunDir {
    fn create(parent: &Path) -> Result<Self, String> {
        use std::hash::{BuildHasher, Hasher};
        fs::create_dir_all(parent).map_err(|e| format!("cannot create {}: {e}", parent.display()))?;
        for _ in 0..8 {
            // RandomState is seeded from the OS, so the name is unpredictable to other local users.
            let nonce = std::collections::hash_map::RandomState::new().build_hasher().finish();
            let dir = parent.join(format!("hs-{}-{nonce:016x}", std::process::id()));
            match fs::create_dir(&dir) {
                Ok(()) => return Ok(Self(dir)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(format!("cannot create {}: {e}", dir.display())),
            }
        }
        Err("cannot allocate a private handshake directory".to_owned())
    }

    fn handshake_file(&self) -> PathBuf {
        self.0.join("handshake.json")
    }
}

impl Drop for PrivateRunDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// The handshake file requested through [`HANDSHAKE_ENV`], if any.
pub fn external_handshake_path() -> Result<Option<PathBuf>, String> {
    let Some(raw) = std::env::var_os(HANDSHAKE_ENV).filter(|v| !v.is_empty()) else {
        return Ok(None);
    };
    let path = PathBuf::from(raw);
    if !path.is_absolute() {
        return Err(format!("{HANDSHAKE_ENV} must be an absolute path"));
    }
    if path.is_dir() {
        return Err(format!("{HANDSHAKE_ENV} must name a file, not a directory"));
    }
    Ok(Some(path))
}

pub struct Supervisor {
    // Declared first so the child is reaped before anything else is torn down. `None` when the
    // host attached to a service that an external harness owns.
    child: Option<ManagedChild>,
    connection: RuntimeConnection,
}

impl Supervisor {
    /// Honors `HIVO_STUDIO_HANDSHAKE_FILE`; otherwise launches the service with a private,
    /// per-run handshake file that is removed once consumed.
    pub fn start(config: &LaunchConfig, timeout: Duration) -> Result<Self, String> {
        match external_handshake_path()? {
            Some(path) => Self::start_with_external_handshake(config, &path, timeout),
            None => Self::start_standalone(config, timeout),
        }
    }

    fn start_standalone(config: &LaunchConfig, timeout: Duration) -> Result<Self, String> {
        let run_dir = PrivateRunDir::create(&config.app_data_dir.join("run"))?;
        let handshake_file = run_dir.handshake_file();
        let mut command = config.command(&handshake_file)?;
        Self::start_command(&mut command, &handshake_file, timeout)
    }

    /// Attaches to a live service described by `handshake_file`; if none is running there, starts
    /// the service so that it writes its handshake to that path, leaving the file in place for the harness.
    fn start_with_external_handshake(config: &LaunchConfig, handshake_file: &Path, timeout: Duration) -> Result<Self, String> {
        if let Some(parent) = handshake_file.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("cannot create {}: {e}", parent.display()))?;
        }
        match fs::read_to_string(handshake_file).ok().map(|text| HandshakeInfo::parse(&text)) {
            Some(Ok(info)) => {
                let connection = info.connection();
                match service_request(&connection, "GET", "/api/health", None) {
                    Ok(200) => return Ok(Self { child: None, connection }),
                    Ok(code) => return Err(format!("external service rejected the handshake (HTTP {code})")),
                    Err(_) => {} // stale file from a service that is gone
                }
            }
            Some(Err(HandshakeError::Invalid(m))) => return Err(format!("invalid handshake: {m}")),
            _ => {}
        }
        let mut command = config.command(handshake_file)?;
        Self::launch(&mut command, handshake_file, timeout, true)
    }

    /// Spawns `command`, waits for a valid handshake in `handshake_file` and a healthy service.
    pub fn start_command(command: &mut Command, handshake_file: &Path, timeout: Duration) -> Result<Self, String> {
        Self::launch(command, handshake_file, timeout, false)
    }

    fn launch(command: &mut Command, handshake_file: &Path, timeout: Duration, keep_handshake: bool) -> Result<Self, String> {
        let _ = fs::remove_file(handshake_file);
        let mut child = ManagedChild::spawn(command)?;
        let deadline = Instant::now() + timeout;

        let handshake = loop {
            if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                return Err(format!("service exited before handshake ({status}); see service.log"));
            }
            if let Ok(text) = fs::read_to_string(handshake_file) {
                match HandshakeInfo::parse(&text) {
                    Ok(info) => break info,
                    Err(HandshakeError::Invalid(m)) => {
                        let _ = fs::remove_file(handshake_file);
                        return Err(format!("invalid handshake: {m}"));
                    }
                    Err(HandshakeError::Malformed(_)) => {}
                }
            }
            if Instant::now() >= deadline {
                return Err("timed out waiting for the service handshake".to_owned());
            }
            thread::sleep(POLL_INTERVAL);
        };
        if !keep_handshake {
            let _ = fs::remove_file(handshake_file);
        }

        let connection = handshake.connection();
        loop {
            match check_health(&connection) {
                Ok(()) => break,
                Err(err) if Instant::now() >= deadline => return Err(format!("service unhealthy: {err}")),
                Err(_) => {
                    if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                        return Err(format!("service exited during startup ({status})"));
                    }
                    thread::sleep(POLL_INTERVAL);
                }
            }
        }
        Ok(Self { child: Some(child), connection })
    }

    pub fn connection(&self) -> &RuntimeConnection {
        &self.connection
    }

    /// The owned service process; `None` when attached to an externally owned service.
    pub fn child_id(&self) -> Option<u32> {
        self.child.as_ref().map(ManagedChild::id)
    }

    pub fn shutdown(&mut self) {
        if let Some(child) = self.child.as_mut() {
            child.terminate();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn handshake_json(version: &str, port: i64, pid: i64, token: &str) -> String {
        serde_json::json!({
            "protocol_version": version, "port": port, "pid": pid,
            "started_at": "2026-12-02T20:00:00Z", "auth_token": token,
        })
        .to_string()
    }

    #[test]
    fn handshake_accepts_valid_payload() {
        let info = HandshakeInfo::parse(&handshake_json("1.0.0", 49152, 4242, "tok")).unwrap();
        let conn = info.connection();
        assert_eq!(conn.base_url, "http://127.0.0.1:49152");
        assert_eq!((conn.pid, conn.protocol_version.as_str()), (4242, "1.0.0"));
        assert!(!format!("{info:?}{conn:?}").contains("tok\""), "token must not appear in Debug");
    }

    #[test]
    fn handshake_rejects_wrong_version_and_bad_fields() {
        for (version, port, pid, token) in [
            ("2.0.0", 5000, 1, "t"),
            ("1.0", 5000, 1, "t"),
            ("1.0.0", 0, 1, "t"),
            ("1.0.0", 65536, 1, "t"),
            ("1.0.0", -1, 1, "t"),
            ("1.0.0", 5000, 0, "t"),
            ("1.0.0", 5000, 1, "   "),
            ("1.0.0", 5000, 1, "a\r\nx-evil: 1"),
        ] {
            let result = HandshakeInfo::parse(&handshake_json(version, port, pid, token));
            assert!(matches!(result, Err(HandshakeError::Invalid(_))), "{version}/{port}/{pid}/{token:?}");
        }
    }

    #[test]
    fn handshake_partial_write_is_retryable_not_invalid() {
        assert!(matches!(HandshakeInfo::parse("{\"protocol_ver"), Err(HandshakeError::Malformed(_))));
        assert!(matches!(HandshakeInfo::parse("{}"), Err(HandshakeError::Malformed(_))));
    }

    #[cfg(windows)]
    fn sleeper() -> Command {
        let mut cmd = Command::new("cmd.exe");
        cmd.args(["/C", "ping -n 120 127.0.0.1 >NUL"]).stdin(Stdio::null()).stdout(Stdio::null());
        cmd
    }

    #[cfg(windows)]
    #[test]
    fn job_object_close_kills_child_without_explicit_kill() {
        let mut child = ManagedChild::spawn(&mut sleeper()).unwrap();
        let job = child.job.take().expect("job assigned");
        drop(job);
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if child.child.try_wait().unwrap().is_some() {
                break;
            }
            assert!(Instant::now() < deadline, "child survived Job Object close");
            thread::sleep(Duration::from_millis(50));
        }
    }

    #[cfg(windows)]
    #[test]
    fn dropping_managed_child_reaps_process() {
        let child = ManagedChild::spawn(&mut sleeper()).unwrap();
        let pid = child.id();
        drop(child);
        let out = Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH"])
            .output()
            .unwrap();
        assert!(!String::from_utf8_lossy(&out.stdout).contains(&pid.to_string()));
    }

    fn python_for_tests() -> Option<PathBuf> {
        let candidate = std::env::var_os("HIVO_PYTHON_EXE").map(PathBuf::from).unwrap_or_else(|| "python".into());
        Command::new(&candidate).arg("--version").output().ok().filter(|o| o.status.success())?;
        Some(candidate)
    }

    fn scratch(name: &str) -> PathBuf {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("target").join("test-scratch").join(name);
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    const STUB: &str = r#"
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
hs = sys.argv[sys.argv.index("--handshake-file") + 1]
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/api/health" and self.headers.get("x-hivo-auth-token") == "stub-token"
        self.send_response(200 if ok else 401); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
    def log_message(self, *a): pass
srv = HTTPServer(("127.0.0.1", 0), H)
info = {"protocol_version": os.environ.get("STUB_PROTOCOL", "1.0.0"), "port": srv.server_address[1],
        "pid": os.getpid(), "started_at": "now", "auth_token": "stub-token"}
open(hs + ".tmp", "w").write(json.dumps(info)); os.replace(hs + ".tmp", hs)
srv.serve_forever()
"#;

    fn stub_command(python: &Path, dir: &Path, handshake: &Path, protocol: &str) -> Command {
        let script = dir.join("stub.py");
        fs::write(&script, STUB).unwrap();
        let mut cmd = Command::new(python);
        cmd.arg(&script).arg("--handshake-file").arg(handshake).env("STUB_PROTOCOL", protocol);
        cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
        cmd
    }

    #[test]
    fn supervisor_handshake_health_and_shutdown_with_stub_service() {
        let Some(python) = python_for_tests() else {
            eprintln!("python unavailable; skipping stub-service supervisor test");
            return;
        };
        let dir = scratch("supervisor-ok");
        let handshake = dir.join("hs.json");
        let mut supervisor =
            Supervisor::start_command(&mut stub_command(&python, &dir, &handshake, "1.0.0"), &handshake, Duration::from_secs(30))
                .expect("supervisor starts");
        let conn = supervisor.connection().clone();
        assert!(!handshake.exists(), "handshake file consumed");
        assert_eq!(service_request(&conn, "GET", "/api/health", None), Ok(200));

        let wrong = RuntimeConnection { auth_token: "wrong".into(), ..conn.clone() };
        assert_eq!(service_request(&wrong, "GET", "/api/health", None), Ok(401));

        supervisor.shutdown();
        let deadline = Instant::now() + Duration::from_secs(10);
        while service_request(&conn, "GET", "/api/health", None).is_ok() {
            assert!(Instant::now() < deadline, "service still reachable after shutdown");
            thread::sleep(Duration::from_millis(100));
        }
    }

    #[test]
    fn supervisor_rejects_wrong_protocol_and_reaps_child() {
        let Some(python) = python_for_tests() else {
            eprintln!("python unavailable; skipping stub-service supervisor test");
            return;
        };
        let dir = scratch("supervisor-badproto");
        let handshake = dir.join("hs.json");
        let result =
            Supervisor::start_command(&mut stub_command(&python, &dir, &handshake, "9.9.9"), &handshake, Duration::from_secs(30));
        let err = result.err().expect("wrong protocol must fail");
        assert!(err.contains("protocol_version"), "{err}");
    }

    #[test]
    fn supervisor_reports_early_exit() {
        let Some(python) = python_for_tests() else { return };
        let dir = scratch("supervisor-exit");
        let handshake = dir.join("hs.json");
        let mut cmd = Command::new(python);
        cmd.args(["-c", "raise SystemExit(3)"]).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
        let err = Supervisor::start_command(&mut cmd, &handshake, Duration::from_secs(30)).err().unwrap();
        assert!(err.contains("exited before handshake"), "{err}");
    }

    fn config_with_python(python: PathBuf, dir: &Path) -> LaunchConfig {
        LaunchConfig {
            python,
            service_root: None,
            app_data_dir: dir.join("data"),
            log_path: dir.join("logs").join("service.log"),
        }
    }

    #[test]
    fn private_run_dirs_are_unique_and_removed_on_drop() {
        let parent = scratch("private-run");
        let (a, b) = (PrivateRunDir::create(&parent).unwrap(), PrivateRunDir::create(&parent).unwrap());
        assert_ne!(a.0, b.0);
        let path = a.0.clone();
        assert!(path.is_dir());
        drop(a);
        assert!(!path.exists());
    }

    #[test]
    fn external_handshake_is_attached_and_preserved() {
        let Some(python) = python_for_tests() else { return };
        let dir = scratch("supervisor-external");
        let handshake = dir.join("shared").join("hs.json");
        fs::create_dir_all(handshake.parent().unwrap()).unwrap();
        let harness_service =
            Supervisor::launch(&mut stub_command(&python, &dir, &handshake, "1.0.0"), &handshake, Duration::from_secs(30), true)
                .expect("harness-owned service starts");
        assert!(handshake.exists(), "harness handshake must be kept");

        let config = config_with_python(PathBuf::from("python-that-must-not-be-spawned"), &dir);
        let mut attached = Supervisor::start_with_external_handshake(&config, &handshake, Duration::from_secs(30))
            .expect("attaches without spawning");
        assert_eq!(attached.child_id(), None);
        assert_eq!(attached.connection(), harness_service.connection());
        attached.shutdown();
        assert_eq!(service_request(attached.connection(), "GET", "/api/health", None), Ok(200), "attach must not stop the external service");
        assert!(handshake.exists());
    }

    #[test]
    fn stale_external_handshake_falls_back_to_starting_the_service() {
        let dir = scratch("supervisor-stale");
        let handshake = dir.join("hs.json");
        fs::write(&handshake, handshake_json("1.0.0", 1, 4242, "stale")).unwrap();
        let config = config_with_python(dir.join("missing-python.exe"), &dir);
        let err = Supervisor::start_with_external_handshake(&config, &handshake, Duration::from_secs(5)).err().unwrap();
        assert!(err.contains("failed to start service process"), "{err}");

        fs::write(&handshake, handshake_json("2.0.0", 5000, 1, "t")).unwrap();
        let err = Supervisor::start_with_external_handshake(&config, &handshake, Duration::from_secs(5)).err().unwrap();
        assert!(err.contains("invalid handshake"), "{err}");
    }
}
