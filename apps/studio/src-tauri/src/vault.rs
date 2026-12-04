//! Per-user credential vault.
//!
//! Secrets live in `%LOCALAPPDATA%\MiniHivoDesktop\vault.bin`, encrypted with Windows DPAPI
//! (current-user scope). The webview only ever sees booleans; plaintext keys are handed to the
//! Python service solely over the authenticated loopback channel.
//!
//! On non-Windows hosts (development only) the file is written with owner-only permissions and
//! is NOT encrypted.

use std::{
    collections::BTreeMap,
    fs, io,
    path::{Path, PathBuf},
    sync::Mutex,
};

use crate::supervisor::{service_request, RuntimeConnection};

const MAGIC: &[u8; 4] = b"MHV1";
pub const MAX_PROVIDER_LEN: usize = 64;
pub const MAX_KEY_LEN: usize = 8192;
/// Providers reported as `false` in the status map until a key is stored.
pub const KNOWN_PROVIDERS: &[&str] = &["anthropic", "deepseek", "gemini", "openai", "openrouter"];

pub fn validate_provider(provider: &str) -> Result<(), String> {
    let ok = !provider.is_empty()
        && provider.len() <= MAX_PROVIDER_LEN
        && provider.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'_');
    if ok {
        Ok(())
    } else {
        Err(format!("provider must match [a-z0-9_-]{{1,{MAX_PROVIDER_LEN}}}"))
    }
}

fn validate_api_key(key: &str) -> Result<(), String> {
    if key.trim().is_empty() {
        Err("API key must not be blank".into())
    } else if key.len() > MAX_KEY_LEN || key.chars().any(|c| c.is_control()) {
        Err("API key is too long or contains control characters".into())
    } else {
        Ok(())
    }
}

#[cfg(windows)]
mod dpapi {
    use std::{io, ptr, slice};
    use windows_sys::Win32::{
        Foundation::LocalFree,
        Security::Cryptography::{
            CryptProtectData, CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
        },
    };

    // Application-specific entropy: other DPAPI callers in the same session cannot decrypt the file blindly.
    const ENTROPY: &[u8] = b"ai.minihivo.desktop/vault/v1";

    fn blob(data: &[u8]) -> CRYPT_INTEGER_BLOB {
        CRYPT_INTEGER_BLOB { cbData: data.len() as u32, pbData: data.as_ptr() as *mut u8 }
    }

    fn take_output(out: CRYPT_INTEGER_BLOB, wipe: bool) -> Vec<u8> {
        unsafe {
            let bytes = slice::from_raw_parts(out.pbData, out.cbData as usize).to_vec();
            if wipe {
                ptr::write_bytes(out.pbData, 0, out.cbData as usize);
            }
            LocalFree(out.pbData as _);
            bytes
        }
    }

    pub fn protect(plain: &[u8]) -> io::Result<Vec<u8>> {
        let (input, entropy) = (blob(plain), blob(ENTROPY));
        let mut out = CRYPT_INTEGER_BLOB { cbData: 0, pbData: ptr::null_mut() };
        let ok = unsafe {
            CryptProtectData(&input, ptr::null(), &entropy, ptr::null(), ptr::null(), CRYPTPROTECT_UI_FORBIDDEN, &mut out)
        };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(take_output(out, false))
    }

    pub fn unprotect(cipher: &[u8]) -> io::Result<Vec<u8>> {
        let (input, entropy) = (blob(cipher), blob(ENTROPY));
        let mut out = CRYPT_INTEGER_BLOB { cbData: 0, pbData: ptr::null_mut() };
        let ok = unsafe {
            CryptUnprotectData(&input, ptr::null_mut(), &entropy, ptr::null(), ptr::null(), CRYPTPROTECT_UI_FORBIDDEN, &mut out)
        };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(take_output(out, true))
    }
}

#[cfg(windows)]
fn seal(plain: &[u8]) -> Result<Vec<u8>, String> {
    let cipher = dpapi::protect(plain).map_err(|e| format!("DPAPI encryption failed: {e}"))?;
    Ok([MAGIC.as_slice(), &cipher].concat())
}

#[cfg(windows)]
fn unseal(data: &[u8]) -> Result<Vec<u8>, String> {
    let body = data.strip_prefix(MAGIC.as_slice()).ok_or("unrecognised vault format")?;
    dpapi::unprotect(body).map_err(|e| format!("DPAPI decryption failed: {e}"))
}

#[cfg(not(windows))]
fn seal(plain: &[u8]) -> Result<Vec<u8>, String> {
    Ok([b"MHV0".as_slice(), plain].concat())
}

#[cfg(not(windows))]
fn unseal(data: &[u8]) -> Result<Vec<u8>, String> {
    data.strip_prefix(b"MHV0".as_slice()).map(<[u8]>::to_vec).ok_or_else(|| "unrecognised vault format".into())
}

fn write_private(path: &Path, bytes: &[u8]) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("bin.tmp");
    {
        use io::Write;
        let mut options = fs::OpenOptions::new();
        options.write(true).create(true).truncate(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        let mut file = options.open(&tmp)?;
        file.write_all(bytes)?;
        file.sync_all()?;
    }
    fs::rename(&tmp, path)
}

pub struct Vault {
    path: PathBuf,
    lock: Mutex<()>,
}

impl Vault {
    pub fn new(path: PathBuf) -> Self {
        Self { path, lock: Mutex::new(()) }
    }

    /// Base directory shared with the host's logs: `%LOCALAPPDATA%\MiniHivoDesktop`.
    pub fn base_dir() -> Result<PathBuf, String> {
        let root = if cfg!(windows) {
            std::env::var_os("LOCALAPPDATA").map(PathBuf::from)
        } else {
            std::env::var_os("XDG_DATA_HOME")
                .map(PathBuf::from)
                .or_else(|| std::env::var_os("HOME").map(|h| Path::new(&h).join(".local").join("share")))
        };
        root.filter(|p| p.is_absolute())
            .map(|p| p.join("MiniHivoDesktop"))
            .ok_or_else(|| "cannot determine the per-user application data directory".to_owned())
    }

    pub fn open_default() -> Result<Self, String> {
        Ok(Self::new(Self::base_dir()?.join("vault.bin")))
    }

    fn load(&self) -> Result<BTreeMap<String, String>, String> {
        let data = match fs::read(&self.path) {
            Ok(d) => d,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(BTreeMap::new()),
            Err(e) => return Err(format!("cannot read vault: {e}")),
        };
        let plain = unseal(&data)?;
        serde_json::from_slice(&plain).map_err(|_| "vault contents are corrupt".to_owned())
    }

    fn store(&self, secrets: &BTreeMap<String, String>) -> Result<(), String> {
        let plain = serde_json::to_vec(secrets).map_err(|e| e.to_string())?;
        let sealed = seal(&plain)?;
        write_private(&self.path, &sealed).map_err(|e| format!("cannot write vault: {e}"))
    }

    pub fn save(&self, provider: &str, api_key: &str) -> Result<(), String> {
        validate_provider(provider)?;
        validate_api_key(api_key)?;
        let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());
        let mut secrets = match self.load() {
            Ok(s) => s,
            Err(_) if self.path.exists() => {
                // An unreadable vault (e.g. copied from another profile) must not block saving; keep it aside.
                let quarantine = self.path.with_extension("bin.unreadable");
                fs::rename(&self.path, quarantine).map_err(|e| format!("cannot quarantine unreadable vault: {e}"))?;
                BTreeMap::new()
            }
            Err(e) => return Err(e),
        };
        secrets.insert(provider.to_owned(), api_key.to_owned());
        self.store(&secrets)
    }

    /// Plaintext access for the host-to-service channel only; never expose through a command.
    pub fn resolve(&self, provider: &str) -> Result<Option<String>, String> {
        validate_provider(provider)?;
        let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());
        Ok(self.load()?.remove(provider))
    }

    pub fn resolve_all(&self) -> Result<BTreeMap<String, String>, String> {
        let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());
        self.load()
    }

    pub fn delete(&self, provider: &str) -> Result<bool, String> {
        validate_provider(provider)?;
        let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());
        let mut secrets = self.load()?;
        let existed = secrets.remove(provider).is_some();
        if existed {
            self.store(&secrets)?;
        }
        Ok(existed)
    }

    /// Provider → configured flag. Never contains key material.
    pub fn status(&self) -> Result<BTreeMap<String, bool>, String> {
        let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());
        let mut status: BTreeMap<String, bool> = KNOWN_PROVIDERS.iter().map(|p| ((*p).to_owned(), false)).collect();
        status.extend(self.load()?.into_keys().map(|p| (p, true)));
        Ok(status)
    }
}

fn expect_ok(status: u16) -> Result<(), String> {
    if (200..300).contains(&status) {
        Ok(())
    } else {
        Err(format!("service rejected the request (HTTP {status})"))
    }
}

/// Contract with the Python service: `PUT /api/provider-secrets/{provider}` with `{"api_key": ...}`.
pub fn push_secret(conn: &RuntimeConnection, provider: &str, api_key: &str) -> Result<(), String> {
    validate_provider(provider)?;
    let body = serde_json::json!({ "api_key": api_key });
    expect_ok(service_request(conn, "PUT", &format!("/api/provider-secrets/{provider}"), Some(&body))?)
}

/// Contract with the Python service: `DELETE /api/provider-secrets/{provider}`.
pub fn push_delete(conn: &RuntimeConnection, provider: &str) -> Result<(), String> {
    validate_provider(provider)?;
    match service_request(conn, "DELETE", &format!("/api/provider-secrets/{provider}"), None)? {
        404 => Ok(()),
        status => expect_ok(status),
    }
}

/// Pushes every stored key to a freshly started service. A provider the service rejects does not
/// stop the others; the error names the providers that failed, never their keys.
pub fn push_all(vault: &Vault, conn: &RuntimeConnection) -> Result<usize, String> {
    let mut pushed = 0;
    let mut failed = Vec::new();
    for (provider, key) in vault.resolve_all()? {
        match push_secret(conn, &provider, &key) {
            Ok(()) => pushed += 1,
            Err(err) => failed.push(format!("{provider}: {err}")),
        }
    }
    if failed.is_empty() {
        Ok(pushed)
    } else {
        Err(format!("could not sync {} provider key(s) ({pushed} synced): {}", failed.len(), failed.join("; ")))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SECRET: &str = "sk-test-PLAINTEXT-secret-1234567890";

    fn temp_vault(name: &str) -> Vault {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("target").join("test-scratch").join(name);
        let _ = fs::remove_dir_all(&dir);
        Vault::new(dir.join("vault.bin"))
    }

    fn contains(haystack: &[u8], needle: &[u8]) -> bool {
        haystack.windows(needle.len()).any(|w| w == needle)
    }

    #[test]
    fn round_trip_status_and_delete() {
        let vault = temp_vault("vault-roundtrip");
        assert_eq!(vault.status().unwrap().get("openai"), Some(&false));
        vault.save("openai", SECRET).unwrap();
        vault.save("custom-llm_2", "another-key").unwrap();

        assert_eq!(vault.resolve("openai").unwrap().as_deref(), Some(SECRET));
        let status = vault.status().unwrap();
        assert_eq!((status["openai"], status["custom-llm_2"], status["anthropic"]), (true, true, false));
        assert!(!format!("{status:?}").contains(SECRET));

        assert!(vault.delete("openai").unwrap());
        assert!(!vault.delete("openai").unwrap());
        assert_eq!(vault.resolve("openai").unwrap(), None);
        assert_eq!(vault.resolve("custom-llm_2").unwrap().as_deref(), Some("another-key"));
    }

    #[test]
    fn vault_file_holds_no_plaintext() {
        let vault = temp_vault("vault-plaintext");
        vault.save("openai", SECRET).unwrap();
        let on_disk = fs::read(&vault.path).unwrap();
        assert!(on_disk.starts_with(MAGIC) || !cfg!(windows));
        if cfg!(windows) {
            assert!(!contains(&on_disk, SECRET.as_bytes()), "secret found in vault.bin");
            assert!(!contains(&on_disk, b"openai"), "provider name found in vault.bin");
            assert!(!vault.path.with_extension("bin.tmp").exists());
        }
    }

    #[cfg(windows)]
    #[test]
    fn tampered_vault_fails_closed_and_save_quarantines_it() {
        let vault = temp_vault("vault-tamper");
        vault.save("openai", SECRET).unwrap();
        let mut data = fs::read(&vault.path).unwrap();
        let last = data.len() - 1;
        data[last] ^= 0xFF;
        fs::write(&vault.path, &data).unwrap();

        assert!(vault.resolve("openai").is_err());
        assert!(vault.status().is_err());
        vault.save("anthropic", "fresh-key").unwrap();
        assert_eq!(vault.resolve("anthropic").unwrap().as_deref(), Some("fresh-key"));
        assert_eq!(vault.resolve("openai").unwrap(), None);
        assert!(vault.path.with_extension("bin.unreadable").exists());
    }

    #[test]
    fn rejects_invalid_provider_and_key() {
        let vault = temp_vault("vault-validation");
        for provider in ["", "OpenAI", "../evil", "a b", &"x".repeat(65)] {
            assert!(vault.save(provider, "k").is_err(), "{provider:?}");
            assert!(vault.resolve(provider).is_err());
        }
        for key in ["", "   ", "line\nbreak", &"k".repeat(MAX_KEY_LEN + 1)] {
            assert!(vault.save("openai", key).is_err());
        }
        assert!(!vault.path.exists());
    }

    #[test]
    fn push_secret_sends_authenticated_put_over_loopback() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut request = Vec::new();
            let mut buf = [0u8; 1024];
            while !request.windows(4).any(|w| w == b"\r\n\r\n") || !String::from_utf8_lossy(&request).contains("}") {
                let n = stream.read(&mut buf).unwrap();
                request.extend_from_slice(&buf[..n]);
            }
            stream.write_all(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n").unwrap();
            String::from_utf8(request).unwrap()
        });
        let conn = RuntimeConnection {
            base_url: format!("http://127.0.0.1:{port}"),
            auth_token: "tok-123".into(),
            protocol_version: "1.0.0".into(),
            pid: 1,
        };
        push_secret(&conn, "openai", SECRET).unwrap();
        let request = server.join().unwrap().to_ascii_lowercase();
        assert!(request.starts_with("put /api/provider-secrets/openai http/1.1"), "{request}");
        assert!(request.contains("x-hivo-auth-token: tok-123"));
        assert!(request.contains(&format!("\"api_key\":\"{}\"", SECRET.to_ascii_lowercase())));
    }

    #[test]
    fn push_all_continues_past_a_rejected_provider() {
        use std::io::{Read, Write};
        use std::time::{Duration, Instant};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let mut lines = Vec::new();
            for status in ["500 Internal Server Error", "204 No Content"] {
                let deadline = Instant::now() + Duration::from_secs(5);
                let mut stream = loop {
                    match listener.accept() {
                        Ok((stream, _)) => break stream,
                        Err(err) if err.kind() == std::io::ErrorKind::WouldBlock && Instant::now() < deadline => {
                            std::thread::sleep(Duration::from_millis(10));
                        }
                        Err(err) => panic!("server timed out waiting for secret push: {err}"),
                    }
                };
                stream.set_nonblocking(false).unwrap();
                stream.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
                let mut request = Vec::new();
                let mut buf = [0u8; 1024];
                while !String::from_utf8_lossy(&request).contains("}") {
                    let n = stream.read(&mut buf).unwrap();
                    assert!(n > 0, "unexpected EOF reading secret push body");
                    request.extend_from_slice(&buf[..n]);
                }
                stream.write_all(format!("HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").as_bytes()).unwrap();
                lines.push(String::from_utf8_lossy(&request).lines().next().unwrap().to_owned());
            }
            lines
        });
        let vault = temp_vault("vault-push-all");
        vault.save("anthropic", "first-key-aaaa").unwrap();
        vault.save("openai", SECRET).unwrap();
        let conn = RuntimeConnection {
            base_url: format!("http://127.0.0.1:{port}"),
            auth_token: "tok-123".into(),
            protocol_version: "1.0.0".into(),
            pid: 1,
        };
        let err = push_all(&vault, &conn).unwrap_err();
        let lines = server.join().unwrap();
        assert!(lines[0].contains("/api/provider-secrets/anthropic") && lines[1].contains("/api/provider-secrets/openai"), "{lines:?}");
        assert!(err.contains("anthropic") && err.contains("1 synced") && !err.contains(SECRET) && !err.contains("first-key-aaaa"), "{err}");
    }

    #[test]
    fn push_secret_rejects_unsafe_provider_before_any_request() {
        let conn = RuntimeConnection {
            base_url: "http://127.0.0.1:9".into(),
            auth_token: "t".into(),
            protocol_version: "1.0.0".into(),
            pid: 1,
        };
        assert!(push_secret(&conn, "../x", "k").unwrap_err().contains("provider"));
        assert!(push_delete(&conn, "a/b").unwrap_err().contains("provider"));
    }
}
