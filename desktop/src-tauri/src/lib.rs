use std::collections::VecDeque;
use std::ffi::OsStr;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::{Emitter, Manager, RunEvent, WindowEvent};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_opener::OpenerExt;

const BOOT_TIMEOUT: Duration = Duration::from_secs(30);
const PIXI_BOOT_TIMEOUT: Duration = Duration::from_secs(180);
const HEALTH_CHECK_TIMEOUT: Duration = Duration::from_secs(3);
const MISSIONS_QUERY_TIMEOUT: Duration = Duration::from_millis(1500);
const GRACEFUL_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(3);
const MAX_HTTP_RESPONSE_BYTES: usize = 512 * 1024;
const STDERR_RING_CAPACITY: usize = 25;

// ---------------------------------------------------------------------------
// Data models
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct BootError {
    pub code: String,
    pub title: String,
    pub message: String,
    pub details: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct DesktopInfo {
    pub version: String,
    pub os: String,
    pub backend_port: Option<u16>,
    pub runtime_kind: Option<String>,
    pub app_dir: String,
    pub boot_status: String,
    pub boot_error: Option<BootError>,
}

#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
struct ReadySignal {
    raptor_ready: bool,
    port: u16,
    token_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct RuntimeSpec {
    kind: String,
    program: PathBuf,
    args: Vec<String>,
    workdir: PathBuf,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct HttpResponse {
    status_code: u16,
    body: String,
}

// ---------------------------------------------------------------------------
// Windows Job Object (prevents orphan uvicorn -> pipeline -> ODM processes)
// ---------------------------------------------------------------------------

#[cfg(windows)]
mod job_object {
    use std::mem::size_of;
    use std::os::windows::io::AsRawHandle;
    use std::process::Child;
    use std::ptr::{null, null_mut};

    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    pub struct JobHandle(HANDLE);

    // Win32 kernel HANDLEs are process-wide and safe to transfer across threads.
    unsafe impl Send for JobHandle {}

    impl Drop for JobHandle {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    CloseHandle(self.0);
                }
                self.0 = null_mut();
            }
        }
    }

    pub fn assign_child(child: &Child) -> Result<JobHandle, String> {
        unsafe {
            let job = CreateJobObjectW(null(), null());
            if job.is_null() {
                return Err("CreateJobObjectW failed".to_string());
            }
            let handle = JobHandle(job);

            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;

            let ok_set = SetInformationJobObject(
                handle.0,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok_set == 0 {
                return Err("SetInformationJobObject(KILL_ON_JOB_CLOSE) failed".to_string());
            }

            let proc_handle = child.as_raw_handle() as HANDLE;
            let ok_assign = AssignProcessToJobObject(handle.0, proc_handle);
            if ok_assign == 0 {
                return Err("AssignProcessToJobObject failed".to_string());
            }

            Ok(handle)
        }
    }
}

// ---------------------------------------------------------------------------
// Managed backend state
// ---------------------------------------------------------------------------

struct BackendProcess {
    child: Child,
    stdin: Option<ChildStdin>,
    port: u16,
    token: String,
    runtime_kind: String,
    #[cfg(windows)]
    _job: Option<job_object::JobHandle>,
}

impl BackendProcess {
    fn shutdown(&mut self) {
        // Close stdin first so Python's RAPTOR_WATCH_STDIN=1 triggers clean exit.
        let _ = self.stdin.take();

        let deadline = Instant::now() + GRACEFUL_SHUTDOWN_TIMEOUT;
        loop {
            match self.child.try_wait() {
                Ok(Some(_)) => break,
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = self.child.kill();
                        let _ = self.child.wait();
                        break;
                    }
                    thread::sleep(Duration::from_millis(50));
                }
                Err(_) => {
                    let _ = self.child.kill();
                    let _ = self.child.wait();
                    break;
                }
            }
        }

        // On Windows, dropping the Job Object closes the handle and kills any
        // surviving descendant processes (pipeline.py / ODM / DensifyPointCloud).
        #[cfg(windows)]
        {
            let _ = self._job.take();
        }
    }
}

struct SharedState {
    app_dir: PathBuf,
    backend: Mutex<Option<BackendProcess>>,
    boot_status: Mutex<String>,
    boot_error: Mutex<Option<BootError>>,
    booting: AtomicBool,
    allow_close: AtomicBool,
    closing_in_progress: AtomicBool,
}

impl SharedState {
    fn new(app_dir: PathBuf) -> Self {
        Self {
            app_dir,
            backend: Mutex::new(None),
            boot_status: Mutex::new("starting".to_string()),
            boot_error: Mutex::new(None),
            booting: AtomicBool::new(false),
            allow_close: AtomicBool::new(false),
            closing_in_progress: AtomicBool::new(false),
        }
    }

    fn shutdown_backend(&self) {
        if let Ok(mut guard) = self.backend.lock() {
            if let Some(mut proc) = guard.take() {
                proc.shutdown();
            }
        }
    }

    fn backend_connection(&self) -> Option<(u16, String)> {
        self.backend
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|b| (b.port, b.token.clone())))
    }

    fn set_boot_error(&self, err: BootError) {
        if let Ok(mut st) = self.boot_status.lock() {
            *st = "error".to_string();
        }
        if let Ok(mut be) = self.boot_error.lock() {
            *be = Some(err);
        }
    }
}

// ---------------------------------------------------------------------------
// Crypto helpers (CSPRNG token + pure-Rust FIPS 180-4 SHA-256)
// ---------------------------------------------------------------------------

fn generate_session_token() -> Result<String, String> {
    let mut bytes = [0u8; 32];
    getrandom::getrandom(&mut bytes).map_err(|e| format!("CSPRNG error: {e}"))?;
    Ok(bytes_to_hex(&bytes))
}

fn bytes_to_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

fn sha256_hex(data: &[u8]) -> String {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];

    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut padded = Vec::with_capacity(data.len() + 72);
    padded.extend_from_slice(data);
    padded.push(0x80);
    while (padded.len() % 64) != 56 {
        padded.push(0);
    }
    padded.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in padded.chunks_exact(64) {
        let mut w = [0u32; 64];
        for (i, word) in w.iter_mut().take(16).enumerate() {
            let o = i * 4;
            *word = u32::from_be_bytes([chunk[o], chunk[o + 1], chunk[o + 2], chunk[o + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }

        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }

        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }

    let mut digest = [0u8; 32];
    for (i, word) in h.iter().enumerate() {
        digest[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    bytes_to_hex(&digest)
}

// ---------------------------------------------------------------------------
// Readiness JSON, lightweight loopback HTTP, and active-mission detection
// ---------------------------------------------------------------------------

fn parse_readiness_line(line: &str) -> Option<ReadySignal> {
    let trimmed = line.trim();
    if !trimmed.starts_with('{') || !trimmed.ends_with('}') {
        return None;
    }
    let parsed: ReadySignal = serde_json::from_str(trimmed).ok()?;
    if !parsed.raptor_ready || parsed.port == 0 {
        return None;
    }
    if parsed.token_sha256.len() != 64 || !parsed.token_sha256.bytes().all(|b| b.is_ascii_hexdigit())
    {
        return None;
    }
    Some(parsed)
}

fn parse_http_response(raw: &[u8]) -> Result<HttpResponse, String> {
    let split = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or_else(|| "Malformed HTTP response (missing header separator)".to_string())?;
    let header_str = String::from_utf8_lossy(&raw[..split]);
    let mut lines = header_str.lines();
    let status_line = lines
        .next()
        .ok_or_else(|| "Malformed HTTP response (empty status line)".to_string())?;
    let status_code = status_line
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok())
        .ok_or_else(|| format!("Invalid HTTP status line: {status_line}"))?;

    let is_chunked = lines.any(|line| {
        if let Some((k, v)) = line.split_once(':') {
            k.trim().eq_ignore_ascii_case("transfer-encoding")
                && v.to_ascii_lowercase().contains("chunked")
        } else {
            false
        }
    });

    let body_bytes = &raw[split + 4..];
    let decoded = if is_chunked {
        decode_chunked_body(body_bytes)?
    } else {
        body_bytes.to_vec()
    };

    Ok(HttpResponse {
        status_code,
        body: String::from_utf8_lossy(&decoded).into_owned(),
    })
}

fn decode_chunked_body(mut input: &[u8]) -> Result<Vec<u8>, String> {
    let mut out = Vec::new();
    loop {
        let crlf = input
            .windows(2)
            .position(|w| w == b"\r\n")
            .ok_or_else(|| "Malformed chunked body (missing chunk size CRLF)".to_string())?;
        let size_line = std::str::from_utf8(&input[..crlf])
            .map_err(|_| "Invalid UTF-8 in chunk size".to_string())?;
        let size_hex = size_line.split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(size_hex, 16)
            .map_err(|_| format!("Invalid chunk size: {size_hex}"))?;
        input = &input[crlf + 2..];
        if size == 0 {
            break;
        }
        if input.len() < size + 2 {
            return Err("Truncated chunked HTTP body".to_string());
        }
        out.extend_from_slice(&input[..size]);
        input = &input[size + 2..];
    }
    Ok(out)
}

fn loopback_http_get(
    port: u16,
    path: &str,
    token: &str,
    timeout: Duration,
) -> Result<HttpResponse, String> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream =
        TcpStream::connect_timeout(&addr, timeout).map_err(|e| format!("TCP connect error: {e}"))?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let req = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Raptor-Token: {token}\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
    );
    stream
        .write_all(req.as_bytes())
        .map_err(|e| format!("TCP write error: {e}"))?;

    let mut raw = Vec::new();
    let mut reader = stream.take(MAX_HTTP_RESPONSE_BYTES as u64);
    reader
        .read_to_end(&mut raw)
        .map_err(|e| format!("TCP read error: {e}"))?;
    parse_http_response(&raw)
}

fn has_active_mission(json_body: &str) -> bool {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(json_body) else {
        return false;
    };
    match val.get("active") {
        Some(serde_json::Value::Null) | None => false,
        Some(serde_json::Value::Bool(b)) => *b,
        Some(serde_json::Value::String(s)) => !s.trim().is_empty(),
        Some(_) => true,
    }
}

// ---------------------------------------------------------------------------
// Path validation for open_in_file_manager (local paths only; reject UNC/URLs)
// ---------------------------------------------------------------------------

fn validate_local_path_syntax(raw: &str) -> Result<(), String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("La ruta está vacía.".to_string());
    }
    if trimmed.contains('\0') || trimmed.chars().any(|c| c.is_control()) {
        return Err("La ruta contiene caracteres de control no permitidos.".to_string());
    }
    // Reject UNC / network shares / device namespaces.
    if trimmed.starts_with(r"\\") || trimmed.starts_with("//") {
        return Err("Las rutas de red UNC o de dispositivo no están permitidas.".to_string());
    }
    // Reject any URL scheme (http://, file://, mailto:, javascript:, etc.).
    // Allow Windows drive letters like C:\ or C:/ (single ASCII letter + ':').
    if trimmed.contains("://") {
        return Err("Las URL no están permitidas en open_in_file_manager.".to_string());
    }
    if let Some(colon_idx) = trimmed.find(':') {
        let bytes = trimmed.as_bytes();
        let is_win_drive = colon_idx == 1
            && bytes[0].is_ascii_alphabetic()
            && matches!(bytes.get(2), Some(b'\\') | Some(b'/'));
        if !is_win_drive {
            return Err("Esquema de ruta no permitido; solo se aceptan rutas locales.".to_string());
        }
    }
    Ok(())
}

fn validate_local_path(raw: &str) -> Result<PathBuf, String> {
    validate_local_path_syntax(raw)?;
    let trimmed = raw.trim();
    let candidate = Path::new(trimmed);
    let canonical = fs::canonicalize(candidate)
        .map_err(|e| format!("La ruta local no existe o no es accesible: {e}"))?;

    let canonical_str = canonical.to_string_lossy();
    // On Windows, canonicalize returns \\?\C:\... (local) or \\?\UNC\server\share (network).
    if canonical_str.starts_with(r"\\?\UNC\") || canonical_str.starts_with(r"\\.\") {
        return Err("La ruta apunta a un recurso UNC no permitido.".to_string());
    }

    let cleaned = if let Some(stripped) = canonical_str.strip_prefix(r"\\?\") {
        PathBuf::from(stripped)
    } else {
        canonical
    };

    let meta =
        fs::metadata(&cleaned).map_err(|e| format!("No se pudo leer metadatos de la ruta: {e}"))?;
    if !meta.is_dir() && !meta.is_file() {
        return Err("La ruta debe ser un archivo o directorio local regular.".to_string());
    }
    Ok(cleaned)
}

// ---------------------------------------------------------------------------
// Deterministic Python runtime resolution (no broken system-Python fallback)
// ---------------------------------------------------------------------------

fn is_raptor_root(dir: &Path) -> bool {
    dir.join("pixi.toml").is_file()
        || dir.join("core").join("cli.py").is_file()
        || dir.join("webapp").join("main.py").is_file()
}

fn resolve_app_dir_with(
    exe_dir: &Path,
    resource_dir: Option<&Path>,
    env_app_dir: Option<&str>,
    dev_repo_root: Option<&Path>,
) -> PathBuf {
    if let Some(env_dir) = env_app_dir.map(str::trim).filter(|s| !s.is_empty()) {
        let p = PathBuf::from(env_dir);
        if p.is_dir() {
            return p;
        }
    }

    let mut starts: Vec<PathBuf> = vec![exe_dir.to_path_buf()];
    if let Some(res) = resource_dir {
        starts.push(res.to_path_buf());
    }
    if let Some(dev_root) = dev_repo_root {
        starts.push(dev_root.to_path_buf());
    }

    for start in starts {
        let mut cur = Some(start.as_path());
        for _ in 0..7 {
            if let Some(dir) = cur {
                if is_raptor_root(dir) {
                    return dir.to_path_buf();
                }
                cur = dir.parent();
            }
        }
    }

    resource_dir
        .map(Path::to_path_buf)
        .unwrap_or_else(|| exe_dir.to_path_buf())
}

fn resolve_app_dir(exe_dir: &Path, resource_dir: Option<&Path>) -> PathBuf {
    let env_dir = std::env::var("RAPTOR_APP_DIR").ok();
    #[cfg(debug_assertions)]
    let dev_root: Option<PathBuf> = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(Path::parent)
        .map(Path::to_path_buf);
    #[cfg(not(debug_assertions))]
    let dev_root: Option<PathBuf> = None;

    resolve_app_dir_with(exe_dir, resource_dir, env_dir.as_deref(), dev_root.as_deref())
}

fn compute_boot_timeout(runtime_kind: &str, env_override: Option<&str>) -> Duration {
    if let Some(raw) = env_override.map(str::trim).filter(|s| !s.is_empty()) {
        if let Ok(secs) = raw.parse::<u64>() {
            if secs > 0 {
                return Duration::from_secs(secs);
            }
        }
    }
    if runtime_kind == "pixi" {
        PIXI_BOOT_TIMEOUT
    } else {
        BOOT_TIMEOUT
    }
}

fn find_in_path(binary_names: &[&str], path_var: Option<&OsStr>) -> Option<PathBuf> {
    let path_var = path_var?;
    for dir in std::env::split_paths(path_var) {
        for name in binary_names {
            let candidate = dir.join(name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn resolve_runtime_with(
    app_dir: &Path,
    exe_dir: &Path,
    env_raptor_python: Option<&str>,
    path_var: Option<&OsStr>,
    home_dir: Option<&Path>,
    is_windows: bool,
) -> Result<RuntimeSpec, BootError> {
    let mut tried: Vec<String> = Vec::new();

    // 1. Explicit RAPTOR_PYTHON override
    if let Some(raw_py) = env_raptor_python.map(str::trim).filter(|s| !s.is_empty()) {
        let py_path = PathBuf::from(raw_py);
        if py_path.is_file() {
            return Ok(RuntimeSpec {
                kind: "raptor_python".to_string(),
                program: py_path,
                args: vec![
                    "-m".to_string(),
                    "core.cli".to_string(),
                    "webapp".to_string(),
                ],
                workdir: app_dir.to_path_buf(),
            });
        }
        return Err(BootError {
            code: "INVALID_RAPTOR_PYTHON".to_string(),
            title: "RAPTOR_PYTHON apunta a un ejecutable inexistente".to_string(),
            message: format!(
                "La variable de entorno RAPTOR_PYTHON ('{raw_py}') no existe o no es un archivo ejecutable."
            ),
            details: format!("RAPTOR_PYTHON={raw_py}\napp_dir={}", app_dir.display()),
        });
    }
    tried.push("RAPTOR_PYTHON (no definida)".to_string());

    // 2. Embedded runtime next to executable or inside app_dir
    let rel_candidates: &[&str] = if is_windows {
        &[
            "runtime/python.exe",
            ".pixi/envs/default/python.exe",
        ]
    } else {
        &[
            "runtime/bin/python",
            "runtime/python",
            ".pixi/envs/default/bin/python",
        ]
    };

    for base in [exe_dir, app_dir] {
        for rel in rel_candidates {
            let candidate = base.join(rel);
            if candidate.is_file() {
                return Ok(RuntimeSpec {
                    kind: "embedded".to_string(),
                    program: candidate,
                    args: vec![
                        "-m".to_string(),
                        "core.cli".to_string(),
                        "webapp".to_string(),
                    ],
                    workdir: app_dir.to_path_buf(),
                });
            }
            tried.push(candidate.display().to_string());
        }
    }

    // 3. pixi (PATH, ~/.pixi/bin/pixi, %USERPROFILE%\.pixi\bin\pixi.exe)
    let pixi_names: &[&str] = if is_windows {
        &["pixi.exe", "pixi.cmd", "pixi"]
    } else {
        &["pixi"]
    };

    let mut pixi_bin = find_in_path(pixi_names, path_var);
    if pixi_bin.is_none() {
        if let Some(home) = home_dir {
            let default_pixi = if is_windows {
                home.join(".pixi").join("bin").join("pixi.exe")
            } else {
                home.join(".pixi").join("bin").join("pixi")
            };
            if default_pixi.is_file() {
                pixi_bin = Some(default_pixi);
            } else {
                tried.push(default_pixi.display().to_string());
            }
        }
    }

    if let Some(pixi) = pixi_bin {
        let manifest = app_dir.join("pixi.toml");
        if manifest.is_file() {
            return Ok(RuntimeSpec {
                kind: "pixi".to_string(),
                program: pixi,
                args: vec![
                    "run".to_string(),
                    "--manifest-path".to_string(),
                    manifest.to_string_lossy().into_owned(),
                    "python".to_string(),
                    "-m".to_string(),
                    "core.cli".to_string(),
                    "webapp".to_string(),
                ],
                workdir: app_dir.to_path_buf(),
            });
        }
        return Err(BootError {
            code: "PIXI_MANIFEST_MISSING".to_string(),
            title: "No se encontró pixi.toml en el directorio de Raptor".to_string(),
            message: format!(
                "Se encontró pixi en '{}', pero falta '{}'. Configura RAPTOR_APP_DIR o RAPTOR_PYTHON.",
                pixi.display(),
                manifest.display()
            ),
            details: format!(
                "pixi={}\napp_dir={}\nmanifest_esperado={}",
                pixi.display(),
                app_dir.display(),
                manifest.display()
            ),
        });
    }

    Err(BootError {
        code: "RUNTIME_NOT_FOUND".to_string(),
        title: "No se encontró un entorno Python válido para Raptor".to_string(),
        message: "Instala pixi (recomendado) o define la variable de entorno RAPTOR_PYTHON apuntando al entorno Python de Raptor.".to_string(),
        details: format!(
            "app_dir={}\nRutas revisadas:\n- {}",
            app_dir.display(),
            tried.join("\n- ")
        ),
    })
}

fn resolve_runtime(app_dir: &Path, exe_dir: &Path) -> Result<RuntimeSpec, BootError> {
    let env_py = std::env::var("RAPTOR_PYTHON").ok();
    let path_var = std::env::var_os("PATH");
    let home_dir = std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from);
    resolve_runtime_with(
        app_dir,
        exe_dir,
        env_py.as_deref(),
        path_var.as_deref(),
        home_dir.as_deref(),
        cfg!(windows),
    )
}

// ---------------------------------------------------------------------------
// Backend boot orchestration
// ---------------------------------------------------------------------------

fn emit_boot_error(app: &tauri::AppHandle, state: &SharedState, err: BootError) {
    state.set_boot_error(err.clone());
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.emit("raptor-boot-error", &err);
    }
}

fn wait_for_health_endpoint(port: u16, token: &str, timeout: Duration) -> Result<(), String> {
    let deadline = Instant::now() + timeout;
    let mut last_err = String::from("sin respuesta");
    while Instant::now() < deadline {
        match loopback_http_get(port, "/api/system/health", token, Duration::from_millis(600)) {
            Ok(resp) if resp.status_code == 200 => return Ok(()),
            Ok(resp) if resp.status_code == 401 || resp.status_code == 403 => {
                return Err(format!(
                    "Autenticación rechazada por /api/system/health (HTTP {})",
                    resp.status_code
                ));
            }
            Ok(resp) => {
                last_err = format!("HTTP {}", resp.status_code);
            }
            Err(e) => {
                last_err = e;
            }
        }
        thread::sleep(Duration::from_millis(100));
    }
    Err(format!(
        "El backend no respondió HTTP 200 en /api/system/health dentro de {} s ({last_err})",
        timeout.as_secs()
    ))
}

fn spawn_backend_async(app: tauri::AppHandle) {
    let state = app.state::<Arc<SharedState>>().inner().clone();
    if state
        .booting
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }

    if let Ok(mut st) = state.boot_status.lock() {
        *st = "starting".to_string();
    }
    if let Ok(mut be) = state.boot_error.lock() {
        *be = None;
    }

    thread::spawn(move || {
        let result = boot_backend(&app, &state);
        state.booting.store(false, Ordering::SeqCst);
        if let Err(err) = result {
            emit_boot_error(&app, &state, err);
        }
    });
}

fn boot_backend(app: &tauri::AppHandle, state: &Arc<SharedState>) -> Result<(), BootError> {
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| state.app_dir.clone());

    let runtime = resolve_runtime(&state.app_dir, &exe_dir)?;
    let session_token = generate_session_token().map_err(|e| BootError {
        code: "TOKEN_GEN_FAILED".to_string(),
        title: "No se pudo generar el token de sesión".to_string(),
        message: "Falló el generador criptográfico del sistema operativo.".to_string(),
        details: e,
    })?;
    let expected_sha256 = sha256_hex(session_token.as_bytes());

    let mut cmd = Command::new(&runtime.program);
    cmd.args(&runtime.args)
        .current_dir(&runtime.workdir)
        .env("RAPTOR_RUNTIME", "native")
        .env("RAPTOR_DESKTOP", "1")
        .env("RAPTOR_HOST", "127.0.0.1")
        .env("RAPTOR_PORT", "0")
        .env("RAPTOR_SESSION_TOKEN", &session_token)
        .env("RAPTOR_WATCH_STDIN", "1")
        .env("PYTHONUTF8", "1")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd.spawn().map_err(|e| BootError {
        code: "SPAWN_FAILED".to_string(),
        title: "No se pudo iniciar el servidor local de Raptor".to_string(),
        message: format!("Error al lanzar '{}': {e}", runtime.program.display()),
        details: format!(
            "program={}\nargs={:?}\nworkdir={}",
            runtime.program.display(),
            runtime.args,
            runtime.workdir.display()
        ),
    })?;

    #[cfg(windows)]
    let job = match job_object::assign_child(&child) {
        Ok(j) => Some(j),
        Err(e) => {
            eprintln!("[raptor-desktop] Advertencia Win32 Job Object: {e}");
            None
        }
    };

    let stdin = child.stdin.take();
    let stdout = child.stdout.take().ok_or_else(|| BootError {
        code: "STDOUT_PIPE_MISSING".to_string(),
        title: "No se pudo capturar la salida del backend".to_string(),
        message: "El proceso Python no expuso stdout.".to_string(),
        details: String::new(),
    })?;
    let stderr = child.stderr.take();

    // Continuously drain stderr into a bounded ring buffer for crash diagnostics.
    let stderr_tail = Arc::new(Mutex::new(VecDeque::<String>::with_capacity(
        STDERR_RING_CAPACITY,
    )));
    if let Some(err_stream) = stderr {
        let tail_ref = Arc::clone(&stderr_tail);
        thread::spawn(move || {
            let reader = BufReader::new(err_stream);
            for line in reader.lines().map_while(Result::ok) {
                eprintln!("[raptor-backend] {line}");
                if let Ok(mut buf) = tail_ref.lock() {
                    if buf.len() == STDERR_RING_CAPACITY {
                        buf.pop_front();
                    }
                    buf.push_back(line);
                }
            }
        });
    }

    // Continuously drain stdout: send lines while waiting for readiness, then keep draining
    // so the OS pipe buffer never fills and stalls Python.
    let (tx, rx) = mpsc::channel::<String>();
    thread::spawn(move || {
        let reader = BufReader::new(stdout);
        let mut sender = Some(tx);
        for line in reader.lines().map_while(Result::ok) {
            if let Some(ref s) = sender {
                if s.send(line.clone()).is_err() {
                    sender = None;
                }
            }
            eprintln!("[raptor-backend:out] {line}");
        }
    });

    let boot_timeout = compute_boot_timeout(
        &runtime.kind,
        std::env::var("RAPTOR_BOOT_TIMEOUT_SECS").ok().as_deref(),
    );
    let boot_timeout_secs = boot_timeout.as_secs();
    let deadline = Instant::now() + boot_timeout;
    let ready = loop {
        let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
            let _ = child.kill();
            let _ = child.wait();
            let tail = format_stderr_tail(&stderr_tail);
            return Err(BootError {
                code: "BOOT_TIMEOUT".to_string(),
                title: format!(
                    "El backend de Raptor tardó más de {boot_timeout_secs} s en iniciar"
                ),
                message: "No se recibió la señal de arranque del servidor local (raptor_ready). Si es la primera ejecución con pixi, espera a que termine de crear el entorno o ajusta RAPTOR_BOOT_TIMEOUT_SECS.".to_string(),
                details: tail,
            });
        };

        match rx.recv_timeout(remaining) {
            Ok(line) => {
                if let Some(sig) = parse_readiness_line(&line) {
                    break sig;
                }
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                let _ = child.kill();
                let _ = child.wait();
                let tail = format_stderr_tail(&stderr_tail);
                return Err(BootError {
                    code: "BOOT_TIMEOUT".to_string(),
                    title: format!(
                        "El backend de Raptor tardó más de {boot_timeout_secs} s en iniciar"
                    ),
                    message: "Tiempo agotado esperando el servidor local en 127.0.0.1. En la primera ejecución con pixi puedes aumentar RAPTOR_BOOT_TIMEOUT_SECS.".to_string(),
                    details: tail,
                });
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                let status = child
                    .wait()
                    .map(|s| s.to_string())
                    .unwrap_or_else(|_| "desconocido".to_string());
                let tail = format_stderr_tail(&stderr_tail);
                return Err(BootError {
                    code: "BACKEND_EXITED_EARLY".to_string(),
                    title: "El backend de Raptor se cerró antes de iniciar".to_string(),
                    message: format!("El proceso Python terminó prematuramente ({status})."),
                    details: tail,
                });
            }
        }
    };
    drop(rx);

    // Cryptographically verify session token handshake before trusting the port.
    if !ready.token_sha256.eq_ignore_ascii_case(&expected_sha256) {
        let _ = child.kill();
        let _ = child.wait();
        return Err(BootError {
            code: "TOKEN_MISMATCH".to_string(),
            title: "Falló la verificación del token de sesión".to_string(),
            message: "El hash SHA-256 reportado por el backend no coincide con el token generado por Raptor Desktop.".to_string(),
            details: format!("port={}", ready.port),
        });
    }

    // Confirm /api/system/health accepts our session token on loopback before navigating.
    if let Err(health_err) = wait_for_health_endpoint(ready.port, &session_token, HEALTH_CHECK_TIMEOUT)
    {
        let _ = child.kill();
        let _ = child.wait();
        let tail = format_stderr_tail(&stderr_tail);
        return Err(BootError {
            code: "HEALTH_CHECK_FAILED".to_string(),
            title: "El backend local no superó la comprobación de salud".to_string(),
            message: health_err,
            details: tail,
        });
    }

    let backend_port = ready.port;
    let proc = BackendProcess {
        child,
        stdin,
        port: backend_port,
        token: session_token,
        runtime_kind: runtime.kind,
        #[cfg(windows)]
        _job: job,
    };

    if let Ok(mut guard) = state.backend.lock() {
        *guard = Some(proc);
    }
    if let Ok(mut st) = state.boot_status.lock() {
        *st = "ready".to_string();
    }

    let url_str = format!("http://127.0.0.1:{backend_port}/");
    let url = tauri::Url::parse(&url_str).map_err(|e| BootError {
        code: "INVALID_BACKEND_URL".to_string(),
        title: "URL de backend inválida".to_string(),
        message: format!("No se pudo construir la URL '{url_str}': {e}"),
        details: String::new(),
    })?;

    if let Some(window) = app.get_webview_window("main") {
        window.navigate(url).map_err(|e| BootError {
            code: "NAVIGATE_FAILED".to_string(),
            title: "No se pudo abrir la interfaz de Raptor".to_string(),
            message: format!("Error al navegar a {url_str}: {e}"),
            details: String::new(),
        })?;
    }

    Ok(())
}

fn format_stderr_tail(stderr_tail: &Mutex<VecDeque<String>>) -> String {
    stderr_tail
        .lock()
        .map(|buf| {
            if buf.is_empty() {
                "(sin salida de stderr)".to_string()
            } else {
                buf.iter().cloned().collect::<Vec<_>>().join("\n")
            }
        })
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// Safe IPC commands
// ---------------------------------------------------------------------------

#[tauri::command]
async fn pick_directory(
    app: tauri::AppHandle,
    title: Option<String>,
    default_path: Option<String>,
) -> Result<Option<String>, String> {
    let picked = tauri::async_runtime::spawn_blocking(move || {
        let mut dialog = app.dialog().file();
        if let Some(t) = title.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) {
            dialog = dialog.set_title(t);
        }
        if let Some(dp) = default_path
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
        {
            let path = PathBuf::from(&dp);
            if path.is_dir() {
                dialog = dialog.set_directory(path);
            }
        }
        dialog.blocking_pick_folder()
    })
    .await
    .map_err(|e| format!("Error al abrir el selector de carpetas: {e}"))?;

    match picked {
        Some(file_path) => file_path
            .into_path()
            .map(|p| Some(p.to_string_lossy().into_owned()))
            .map_err(|e| format!("Ruta seleccionada inválida: {e}")),
        None => Ok(None),
    }
}

#[tauri::command]
fn open_in_file_manager(app: tauri::AppHandle, path: String) -> Result<(), String> {
    let validated = validate_local_path(&path)?;
    if validated.is_file() {
        app.opener()
            .reveal_item_in_dir(&validated)
            .map_err(|e| format!("No se pudo mostrar el archivo en el explorador: {e}"))
    } else {
        app.opener()
            .open_path(validated.to_string_lossy().into_owned(), None::<&str>)
            .map_err(|e| format!("No se pudo abrir la carpeta en el explorador: {e}"))
    }
}

#[tauri::command]
fn get_desktop_info(state: tauri::State<'_, Arc<SharedState>>) -> DesktopInfo {
    let (backend_port, runtime_kind) = state
        .backend
        .lock()
        .ok()
        .and_then(|g| g.as_ref().map(|b| (Some(b.port), Some(b.runtime_kind.clone()))))
        .unwrap_or((None, None));
    let boot_status = state
        .boot_status
        .lock()
        .map(|s| s.clone())
        .unwrap_or_else(|_| "unknown".to_string());
    let boot_error = state.boot_error.lock().ok().and_then(|e| e.clone());

    DesktopInfo {
        version: env!("CARGO_PKG_VERSION").to_string(),
        os: std::env::consts::OS.to_string(),
        backend_port,
        runtime_kind,
        app_dir: state.app_dir.to_string_lossy().into_owned(),
        boot_status,
        boot_error,
    }
}

#[tauri::command]
fn retry_boot(app: tauri::AppHandle, window: tauri::WebviewWindow) -> Result<(), String> {
    // Only allow retry from the bundled startup page (not from the remote loopback app).
    if let Ok(url) = window.url() {
        if matches!(url.host_str(), Some("127.0.0.1") | Some("localhost")) {
            return Err("retry_boot solo está disponible en la pantalla de arranque.".to_string());
        }
    }
    let state = app.state::<Arc<SharedState>>();
    if state.backend_connection().is_some() {
        return Ok(());
    }
    spawn_backend_async(app);
    Ok(())
}

// ---------------------------------------------------------------------------
// Safe close handler (M8)
// ---------------------------------------------------------------------------

fn handle_close_requested(window: &tauri::WebviewWindow, api: &tauri::CloseRequestApi) {
    let app = window.app_handle().clone();
    let state = app.state::<Arc<SharedState>>().inner().clone();

    if state.allow_close.load(Ordering::SeqCst) {
        return;
    }

    api.prevent_close();

    if state
        .closing_in_progress
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }

    let win = window.clone();
    thread::spawn(move || {
        let mission_active = state
            .backend_connection()
            .and_then(|(port, token)| {
                loopback_http_get(port, "/api/missions", &token, MISSIONS_QUERY_TIMEOUT).ok()
            })
            .is_some_and(|resp| resp.status_code == 200 && has_active_mission(&resp.body));

        if mission_active {
            let confirmed = app
                .dialog()
                .message("Hay una misión en procesamiento. ¿Deseas cancelarla y cerrar Raptor?")
                .title("Raptor")
                .kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::OkCancelCustom(
                    "Cancelar y cerrar".to_string(),
                    "Seguir procesando".to_string(),
                ))
                .blocking_show();

            if !confirmed {
                state.closing_in_progress.store(false, Ordering::SeqCst);
                return;
            }
        }

        state.shutdown_backend();
        state.allow_close.store(true, Ordering::SeqCst);
        let _ = win.close();
    });
}

// ---------------------------------------------------------------------------
// Application entry point
// ---------------------------------------------------------------------------

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let builder = tauri::Builder::default()
        // Register single-instance first so secondary launches focus the existing window
        // without spawning a duplicate FastAPI backend.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.show();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![
            pick_directory,
            open_in_file_manager,
            get_desktop_info,
            retry_boot,
        ])
        .setup(|app| {
            let exe_dir = std::env::current_exe()
                .ok()
                .and_then(|p| p.parent().map(Path::to_path_buf))
                .unwrap_or_else(|| PathBuf::from("."));
            let resource_dir = app.path().resource_dir().ok();
            let app_dir = resolve_app_dir(&exe_dir, resource_dir.as_deref());
            let state = Arc::new(SharedState::new(app_dir));
            app.manage(state);

            spawn_backend_async(app.handle().clone());
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() == "main" {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    if let Some(webview) = window.app_handle().get_webview_window("main") {
                        handle_close_requested(&webview, api);
                    }
                }
            }
        });

    let app = builder
        .build(tauri::generate_context!())
        .expect("error while building Raptor desktop application");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            if let Some(state) = app_handle.try_state::<Arc<SharedState>>() {
                state.shutdown_backend();
            }
        }
    });
}

// ---------------------------------------------------------------------------
// Unit tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::OsString;

    #[test]
    fn sha256_matches_nist_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn session_token_is_non_empty_64_hex_and_unique() {
        let t1 = generate_session_token().expect("token 1");
        let t2 = generate_session_token().expect("token 2");
        assert_eq!(t1.len(), 64);
        assert!(t1.bytes().all(|b| b.is_ascii_hexdigit()));
        assert_ne!(t1, t2);
    }

    #[test]
    fn parse_readiness_json_accepts_valid_and_rejects_noise() {
        let valid_hash = sha256_hex(b"sample-token");
        let line = format!(
            r#"{{"raptor_ready": true, "port": 54321, "token_sha256": "{valid_hash}"}}"#
        );
        let parsed = parse_readiness_line(&line).expect("valid readiness signal");
        assert!(parsed.raptor_ready);
        assert_eq!(parsed.port, 54321);
        assert_eq!(parsed.token_sha256, valid_hash);

        // Reject noise, false flag, port 0, short hash
        assert!(parse_readiness_line("INFO: Uvicorn running on http://127.0.0.1:8000").is_none());
        assert!(parse_readiness_line(&format!(
            r#"{{"raptor_ready": false, "port": 54321, "token_sha256": "{valid_hash}"}}"#
        ))
        .is_none());
        assert!(parse_readiness_line(&format!(
            r#"{{"raptor_ready": true, "port": 0, "token_sha256": "{valid_hash}"}}"#
        ))
        .is_none());
        assert!(
            parse_readiness_line(r#"{"raptor_ready": true, "port": 54321, "token_sha256": "abc"}"#)
                .is_none()
        );
    }

    #[test]
    fn local_path_validation_rejects_unc_and_urls() {
        for bad in [
            "",
            "   ",
            "\\\\server\\share\\mission",
            "//server/share/mission",
            "\\\\?\\UNC\\server\\share",
            "\\\\.\\pipe\\raptor",
            "https://example.com/payload",
            "http://127.0.0.1:8000/",
            "file:///etc/passwd",
            "mailto:user@example.com",
            "javascript:alert(1)",
            "/tmp/a\0b",
        ] {
            assert!(
                validate_local_path_syntax(bad).is_err(),
                "expected rejection for '{bad}'"
            );
        }

        // Valid Windows drive syntax passes syntax check
        assert!(validate_local_path_syntax(r"D:\ODM\mission_01").is_ok());
        assert!(validate_local_path_syntax("C:/Users/SIATA/Missions").is_ok());
    }

    #[test]
    fn local_path_validation_accepts_existing_dir_and_file() {
        let base = std::env::temp_dir().join(format!(
            "raptor_desktop_test_{}",
            generate_session_token().unwrap()
        ));
        fs::create_dir_all(&base).expect("create temp dir");
        let file = base.join("sample.txt");
        fs::write(&file, "ok").expect("write temp file");

        assert!(validate_local_path(base.to_str().unwrap()).is_ok());
        assert!(validate_local_path(file.to_str().unwrap()).is_ok());
        assert!(validate_local_path(base.join("missing").to_str().unwrap()).is_err());

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn active_mission_detection_handles_missions_payloads() {
        assert!(has_active_mission(
            r#"{"missions":[{"name":"m1"}],"active":"m1","last_run":null}"#
        ));
        assert!(has_active_mission(
            r#"{"missions":[],"active":{"name":"m1","stage":"odm"}}"#
        ));
        assert!(!has_active_mission(
            r#"{"missions":[],"active":null,"last_run":{"name":"m1","ok":true}}"#
        ));
        assert!(!has_active_mission(r#"{"missions":[],"active":""}"#));
        assert!(!has_active_mission(r#"{"missions":[]}"#));
        assert!(!has_active_mission("not json"));
    }

    #[test]
    fn http_response_parser_handles_plain_and_chunked() {
        let plain = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{\"active\":\"vuelo_1\"}";
        let resp = parse_http_response(plain).expect("plain HTTP");
        assert_eq!(resp.status_code, 200);
        assert!(has_active_mission(&resp.body));

        let chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n14\r\n{\"active\":\"vuelo_2\"}\r\n0\r\n\r\n";
        let resp2 = parse_http_response(chunked).expect("chunked HTTP");
        assert_eq!(resp2.status_code, 200);
        assert!(has_active_mission(&resp2.body));
    }

    #[test]
    fn runtime_resolution_follows_priority_without_system_python_fallback() {
        let base = std::env::temp_dir().join(format!(
            "raptor_rt_test_{}",
            generate_session_token().unwrap()
        ));
        let app_dir = base.join("app");
        let exe_dir = base.join("exe");
        fs::create_dir_all(exe_dir.join("runtime").join("bin")).unwrap();
        fs::create_dir_all(&app_dir).unwrap();
        fs::write(app_dir.join("pixi.toml"), "[workspace]\nname='raptor'\n").unwrap();

        // 0. None present -> RUNTIME_NOT_FOUND (never falls back to /usr/bin/python3)
        let err = resolve_runtime_with(&app_dir, &exe_dir, None, Some(OsStr::new("")), None, false)
            .expect_err("should fail when no runtime exists");
        assert_eq!(err.code, "RUNTIME_NOT_FOUND");

        // 1. Embedded runtime found
        let embedded_py = exe_dir.join("runtime").join("bin").join("python");
        fs::write(&embedded_py, "#!/bin/sh\n").unwrap();
        let spec = resolve_runtime_with(&app_dir, &exe_dir, None, None, None, false)
            .expect("embedded runtime");
        assert_eq!(spec.kind, "embedded");
        assert_eq!(spec.program, embedded_py);

        // 2. Explicit RAPTOR_PYTHON overrides embedded runtime
        let custom_py = base.join("custom_python");
        fs::write(&custom_py, "#!/bin/sh\n").unwrap();
        let spec2 = resolve_runtime_with(
            &app_dir,
            &exe_dir,
            Some(custom_py.to_str().unwrap()),
            None,
            None,
            false,
        )
        .expect("RAPTOR_PYTHON override");
        assert_eq!(spec2.kind, "raptor_python");
        assert_eq!(spec2.program, custom_py);

        // 3. Invalid RAPTOR_PYTHON returns actionable error instead of silent fallback
        let err2 = resolve_runtime_with(
            &app_dir,
            &exe_dir,
            Some("/nonexistent/raptor-python"),
            None,
            None,
            false,
        )
        .expect_err("invalid RAPTOR_PYTHON");
        assert_eq!(err2.code, "INVALID_RAPTOR_PYTHON");

        // 4. Pixi resolved from PATH when embedded does not exist
        fs::remove_file(&embedded_py).unwrap();
        let bin_dir = base.join("bin");
        fs::create_dir_all(&bin_dir).unwrap();
        let fake_pixi = bin_dir.join("pixi");
        fs::write(&fake_pixi, "#!/bin/sh\n").unwrap();
        let path_env = OsString::from(bin_dir.as_os_str());
        let spec3 = resolve_runtime_with(&app_dir, &exe_dir, None, Some(&path_env), None, false)
            .expect("pixi fallback");
        assert_eq!(spec3.kind, "pixi");
        assert_eq!(spec3.program, fake_pixi);
        assert!(spec3.args.iter().any(|a| a == "--manifest-path"));

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn resolve_app_dir_never_uses_cwd_and_respects_priority() {
        let base = std::env::temp_dir().join(format!(
            "raptor_appdir_test_{}",
            generate_session_token().unwrap()
        ));
        let exe_dir = base.join("bin");
        let res_dir = base.join("resources");
        let env_dir = base.join("env_override");
        let dev_dir = base.join("dev_repo");
        fs::create_dir_all(&exe_dir).unwrap();
        fs::create_dir_all(&res_dir).unwrap();
        fs::create_dir_all(&env_dir).unwrap();
        fs::create_dir_all(&dev_dir).unwrap();

        // 1. Sin markers y sin dev_repo_root -> cae a resource_dir (o exe_dir), nunca CWD
        let fallback_res = resolve_app_dir_with(&exe_dir, Some(&res_dir), None, None);
        assert_eq!(fallback_res, res_dir);
        let fallback_exe = resolve_app_dir_with(&exe_dir, None, None, None);
        assert_eq!(fallback_exe, exe_dir);

        // 2. dev_repo_root con pixi.toml se resuelve cuando exe/res no tienen markers
        fs::write(dev_dir.join("pixi.toml"), "[workspace]\n").unwrap();
        let from_dev = resolve_app_dir_with(&exe_dir, Some(&res_dir), None, Some(&dev_dir));
        assert_eq!(from_dev, dev_dir);

        // 3. resource_dir con pixi.toml tiene prioridad sobre dev_repo_root
        fs::write(res_dir.join("pixi.toml"), "[workspace]\n").unwrap();
        let from_res = resolve_app_dir_with(&exe_dir, Some(&res_dir), None, Some(&dev_dir));
        assert_eq!(from_res, res_dir);

        // 4. RAPTOR_APP_DIR tiene máxima prioridad
        let from_env = resolve_app_dir_with(
            &exe_dir,
            Some(&res_dir),
            Some(env_dir.to_str().unwrap()),
            Some(&dev_dir),
        );
        assert_eq!(from_env, env_dir);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn compute_boot_timeout_extends_for_pixi_and_honors_env_override() {
        assert_eq!(compute_boot_timeout("embedded", None), Duration::from_secs(30));
        assert_eq!(compute_boot_timeout("raptor_python", None), Duration::from_secs(30));
        assert_eq!(compute_boot_timeout("pixi", None), Duration::from_secs(180));
        assert_eq!(
            compute_boot_timeout("pixi", Some("240")),
            Duration::from_secs(240)
        );
        assert_eq!(
            compute_boot_timeout("embedded", Some("90")),
            Duration::from_secs(90)
        );
        // Invalid or zero override falls back to runtime default
        assert_eq!(
            compute_boot_timeout("pixi", Some("0")),
            Duration::from_secs(180)
        );
        assert_eq!(
            compute_boot_timeout("embedded", Some("not-a-number")),
            Duration::from_secs(30)
        );
    }
}
