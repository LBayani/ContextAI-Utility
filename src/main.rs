// Оконное приложение в любой сборке (и debug, и release): терминал не открывается.
// CLI-режимы подключаются к консоли родителя в attach_console_if_cli().
#![windows_subsystem = "windows"]

mod agent;
mod batch;
mod config;
mod context;
mod context_menu;
mod extension_library;
mod extensions;
mod hardware;
mod ollama_manager;
mod report;
mod requests;
mod tools;
mod win11_menu;

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use image::{ImageFormat, RgbaImage};
use regex::Regex;
use rusqlite::{params, Connection};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::env;
use std::fs;
use std::io::{self, Cursor, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tao::dpi::{LogicalPosition, LogicalSize};
use tao::event::{Event, StartCause, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy};
use tao::window::WindowBuilder;
use tray_icon::menu::{Menu, MenuEvent, MenuItem, PredefinedMenuItem};
use tray_icon::{Icon as TrayIconImage, TrayIconBuilder};
use winreg::enums::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE};
use winreg::RegKey;
use wry::http::Response;
use wry::WebViewBuilder;

const MUTEX_NAME: &str = "Global\\ContextAI_SingleInstance";
const SHOW_EVENT_NAME: &str = "Local\\ContextAI_ShowWindow";

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

const MIN_WINDOW_WIDTH: f64 = 420.0;
const MIN_WINDOW_HEIGHT: f64 = 170.0;
const IDLE_WINDOW_WIDTH: f64 = 680.0;
const IDLE_WINDOW_HEIGHT: f64 = 230.0;

#[derive(Debug, Clone)]
enum UserEvent {
    EvalJs(String),
    ShowWindow,
    HideWindow,
    StartDrag,
    StartResize,
    MoveWindow(i32, i32),
    ResizeWindow(u32, u32),
    OpenSettings,
    HotkeyMain,
    HotkeyScreenshot,
    LaunchRequest(Vec<String>, Option<String>),
    Quit,
}

struct PendingConfirm {
    id: u64,
    result: Mutex<Option<String>>,
    cvar: Condvar,
}

struct AppState {
    cfg: Mutex<Value>,
    proxy: EventLoopProxy<UserEvent>,
    pinned: AtomicBool,
    needs_setup: AtomicBool,
    ui_ready: AtomicBool,
    hotkey_registered: AtomicBool,
    hotkey_error: Mutex<Option<String>>,
    startup_notice: Mutex<Option<String>>,
    pending_paths: Mutex<Vec<String>>,
    pending_run: Mutex<Option<String>>,
    context_chips: Mutex<HashMap<String, context::ContextInfo>>,
    source_hwnd: AtomicU64,
    last_save_dir: Mutex<Option<String>>,
    current_stop_flag: Mutex<Option<Arc<AtomicBool>>>,
    confirm_seq: AtomicU64,
    pending_confirm: Mutex<Option<Arc<PendingConfirm>>>,
    window_pos: Mutex<(i32, i32)>,
    window_size: Mutex<(u32, u32)>,
    hotkey_thread_id: AtomicU64,
    last_warmup_ms: AtomicU64,
}

impl AppState {
    fn js(&self, code: impl Into<String>) {
        let _ = self.proxy.send_event(UserEvent::EvalJs(code.into()));
    }

    fn toast(&self, msg: &str) {
        let safe = serde_json::to_string(msg).unwrap_or_else(|_| "\"\"".to_string());
        self.js(format!("window.showToast && window.showToast({})", safe));
    }

    fn warmup_model(&self) {
        if self.needs_setup.load(Ordering::SeqCst) {
            return;
        }
        if self
            .current_stop_flag
            .lock()
            .ok()
            .and_then(|g| g.clone())
            .is_some()
        {
            return;
        }
        let now_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0);
        let prev = self.last_warmup_ms.load(Ordering::SeqCst);
        if now_ms.saturating_sub(prev) < 30_000 {
            return;
        }
        self.last_warmup_ms.store(now_ms, Ordering::SeqCst);
        let cfg = self.cfg.lock().map(|g| g.clone()).unwrap_or_default();
        std::thread::spawn(move || {
            let ag = agent::Agent::new(cfg);
            ag.warmup(None);
        });
    }
}

const PYWEBVIEW_SHIM: &str = r#"
(function() {
  if (window.pywebview) return;
  let seq = 0;
  const pending = new Map();
  window.__contextai_resolve = function(id, res, err) {
    const p = pending.get(id);
    if (!p) return;
    pending.delete(id);
    if (err) p.reject(new Error(err));
    else p.resolve(res);
  };
  const apiProxy = new Proxy({}, {
    get(_, prop) {
      if (prop === 'then' || typeof prop === 'symbol') return undefined;
      return (...args) => new Promise((resolve, reject) => {
        const id = ++seq;
        pending.set(id, { resolve, reject });
        window.ipc.postMessage(JSON.stringify({ id, method: String(prop), args }));
      });
    }
  });
  window.pywebview = { api: apiProxy };
  if (document.readyState === 'loading') {
    window.addEventListener('DOMContentLoaded', () => {
      setTimeout(() => window.dispatchEvent(new CustomEvent('pywebviewready')), 20);
    });
  } else {
    setTimeout(() => window.dispatchEvent(new CustomEvent('pywebviewready')), 20);
  }
})();
"#;

pub fn normalize_launch_path(arg: &str) -> String {
    let mut path = arg.trim().to_string();
    if path.ends_with('"') {
        path = path.trim_end_matches('"').to_string();
        if path.len() == 2 && path.as_bytes()[1] == b':' {
            path.push('\\');
        }
    }
    if path.len() == 2
        && path.as_bytes()[1] == b':'
        && (path.as_bytes()[0] as char).is_ascii_alphabetic()
    {
        path.push('\\');
    }
    path
}

#[derive(Debug, Default)]
pub struct LaunchArgs {
    pub paths: Vec<String>,
    pub run: Option<String>,
    pub tray: bool,
    pub debug: bool,
    pub doctor: bool,
    pub selftest: bool,
    pub setup_only: bool,
    pub hardware: bool,
    pub no_ui: bool,
    pub menu_install: bool,
    pub menu_uninstall: bool,
    pub menu_status: bool,
    pub write_win11_menu: bool,
    pub scenario: bool,
}

pub fn parse_launch_args(argv: &[String]) -> LaunchArgs {
    let mut out = LaunchArgs::default();
    let mut i = 0;
    while i < argv.len() {
        let arg = &argv[i];
        match arg.as_str() {
            "--run" if i + 1 < argv.len() => {
                out.run = Some(argv[i + 1].clone());
                i += 2;
                continue;
            }
            "--tray" => out.tray = true,
            "--debug" => out.debug = true,
            "--doctor" => out.doctor = true,
            "--selftest" => out.selftest = true,
            "--setup-only" => out.setup_only = true,
            "--hardware" => out.hardware = true,
            "--no-ui" => out.no_ui = true,
            "--install" | "--install-menu" => out.menu_install = true,
            "--uninstall" | "--uninstall-menu" => out.menu_uninstall = true,
            "--status" | "--menu-status" => out.menu_status = true,
            "--write-win11-menu" => out.write_win11_menu = true,
            "--scenario" => out.scenario = true,
            s if !s.starts_with("--") => {
                out.paths.push(normalize_launch_path(s));
            }
            _ => {}
        }
        i += 1;
    }
    out
}

fn claim_single_instance() -> bool {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS};
        use windows_sys::Win32::System::Threading::CreateMutexW;
        let name_w = to_wide_null(MUTEX_NAME);
        let handle = CreateMutexW(std::ptr::null(), 1, name_w.as_ptr());
        let err = GetLastError();
        if err == ERROR_ALREADY_EXISTS {
            if !handle.is_null() {
                CloseHandle(handle);
            }
            return false;
        }
        if handle.is_null() {
            return false;
        }
        // Дескриптор остаётся открытым до завершения процесса
        return true;
    }
    #[cfg(not(windows))]
    true
}

fn post_launch_request(payload: &Value) -> anyhow::Result<PathBuf> {
    let inbox = config::ipc_dir().join("inbox");
    fs::create_dir_all(&inbox)?;
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let name = format!("{}-{}", nanos, std::process::id());
    let tmp = inbox.join(format!("{}.tmp", name));
    let req = inbox.join(format!("{}.json", name));
    fs::write(&tmp, serde_json::to_string(payload)?)?;
    fs::rename(&tmp, &req)?;

    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::Foundation::CloseHandle;
        use windows_sys::Win32::System::Threading::{OpenEventW, SetEvent, EVENT_MODIFY_STATE};
        use windows_sys::Win32::UI::WindowsAndMessaging::AllowSetForegroundWindow;
        AllowSetForegroundWindow(u32::MAX);
        let ev_w = to_wide_null(SHOW_EVENT_NAME);
        let ev = OpenEventW(EVENT_MODIFY_STATE, 0, ev_w.as_ptr());
        if !ev.is_null() {
            SetEvent(ev);
            CloseHandle(ev);
        }
    }
    Ok(req)
}

fn wait_for_launch_ack(req_file: &Path, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if !req_file.exists() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(40));
    }
    !req_file.exists()
}

pub fn drain_launch_requests() -> Vec<Value> {
    let mut requests = Vec::new();
    let inbox = config::ipc_dir().join("inbox");
    let mut files: Vec<PathBuf> = if inbox.exists() {
        fs::read_dir(&inbox)
            .ok()
            .into_iter()
            .flatten()
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("json"))
            .collect()
    } else {
        Vec::new()
    };
    files.sort();
    let legacy = config::show_flag_file();
    if legacy.exists() {
        files.push(legacy);
    }

    for file in files {
        let data = fs::read_to_string(&file)
            .ok()
            .and_then(|s| serde_json::from_str::<Value>(s.trim()).ok())
            .unwrap_or_else(|| json!({}));
        if fs::remove_file(&file).is_ok() {
            requests.push(data);
        }
    }
    requests
}

pub fn merge_launch_requests(requests: &[Value]) -> (Vec<String>, Option<String>) {
    let mut paths = Vec::new();
    let mut run = None;
    for req in requests {
        if let Some(arr) = req.get("paths").and_then(|p| p.as_array()) {
            for p in arr {
                if let Some(s) = p.as_str() {
                    let s_str = s.to_string();
                    if !paths.contains(&s_str) {
                        paths.push(s_str);
                    }
                }
            }
        }
        if let Some(r) = req.get("run").and_then(|r| r.as_str()) {
            if !r.is_empty() {
                run = Some(r.to_string());
            }
        }
    }
    (paths, run)
}

pub fn find_folder_in_text(text: &str) -> Option<String> {
    let re = Regex::new(r#"[A-Za-z]:\\[^\n"<>|?*]*"#).ok()?;
    for mat in re.find_iter(text) {
        let candidate = mat.as_str().trim_end_matches(&[' ', '.', ',', ';', ':', '!', '»'][..]);
        let words: Vec<&str> = candidate.split(' ').collect();
        for end in (1..=words.len()).rev() {
            let path_str = words[..end]
                .join(" ")
                .trim_end_matches(&[' ', '.', ',', ';', ':', '!', '»'][..])
                .to_string();
            let p = Path::new(&path_str);
            if !path_str.is_empty() && p.is_dir() {
                return Some(tools::resolve_path(&path_str).to_string_lossy().to_string());
            }
        }
    }
    None
}

pub fn context_budget_chars(cfg: &Value) -> usize {
    let num_ctx = cfg
        .get("profile")
        .and_then(|p| p.get("num_ctx"))
        .or_else(|| cfg.get("num_ctx"))
        .and_then(|v| v.as_u64())
        .unwrap_or(8192) as usize;
    num_ctx.clamp(3_000, 24_000)
}

fn encode_image_for_ollama(path: &str, max_side: u32) -> Result<String, String> {
    let source = Path::new(path);
    let meta = fs::metadata(source).map_err(|e| e.to_string())?;
    if meta.len() > 64 * 1024 * 1024 {
        return Err("Размер изображения превышает 64 МБ".to_string());
    }
    let max_side = max_side.clamp(256, 4096);
    let img = image::open(source).map_err(|e| e.to_string())?;
    if (img.width() as u64) * (img.height() as u64) > 80_000_000 {
        return Err("Разрешение изображения превышает 80 мегапикселей".to_string());
    }
    let thumb = img.thumbnail(max_side, max_side);
    let rgb = thumb.to_rgb8();
    let mut buf = Cursor::new(Vec::new());
    rgb.write_to(&mut buf, ImageFormat::Jpeg)
        .map_err(|e| e.to_string())?;
    Ok(BASE64.encode(buf.into_inner()))
}

fn set_autostart(enabled: bool) -> Result<(), String> {
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let (key, _) = hkcu
        .create_subkey(r"Software\Microsoft\Windows\CurrentVersion\Run")
        .map_err(|e| e.to_string())?;
    let val_name = "ContextAI";
    if enabled {
        let exe = env::current_exe().map_err(|e| e.to_string())?;
        let cmd = format!("\"{}\" --tray", exe.display());
        key.set_value(val_name, &cmd).map_err(|e| e.to_string())?;
    } else {
        let _ = key.delete_value(val_name);
    }
    Ok(())
}

fn apply_hardware_mode(cfg: &mut Value, mode: &str) -> Result<(), String> {
    if !matches!(mode, "auto" | "eco" | "max" | "manual") {
        return Err("Неизвестный режим железа".to_string());
    }
    cfg["hardware_mode"] = json!(mode);
    cfg["auto_hardware"] = json!(mode != "manual");
    if mode == "manual" {
        return Ok(());
    }
    let hw = hardware::detect();
    let mut profile = hardware::choose_profile(&hw).to_value();
    if mode == "eco" {
        let ctx = profile["num_ctx"].as_u64().unwrap_or(4096).min(4096);
        profile["num_ctx"] = json!(ctx);
        profile["keep_alive"] = json!(if hw.on_battery { "2m" } else { "5m" });
    } else if mode == "max" {
        let ctx = if hw.on_battery {
            profile["num_ctx"].as_u64().unwrap_or(4096).min(4096)
        } else {
            32768
        };
        profile["num_ctx"] = json!(ctx);
        profile["keep_alive"] = json!(if hw.on_battery { "2m" } else { "60m" });
    }
    cfg["num_ctx"] = profile["num_ctx"].clone();
    cfg["keep_alive"] = profile["keep_alive"].clone();
    cfg["profile"] = profile;
    cfg["hardware"] = json!({"fingerprint": hardware::fingerprint(&hw)});
    Ok(())
}

pub fn vk_code(key: &str) -> Option<u32> {
    let k = key.to_lowercase();
    match k.as_str() {
        "space" | " " => Some(0x20),
        "enter" => Some(0x0D),
        "tab" => Some(0x09),
        "backspace" => Some(0x08),
        "insert" => Some(0x2D),
        "delete" => Some(0x2E),
        "home" => Some(0x24),
        "end" => Some(0x23),
        "pageup" => Some(0x21),
        "pagedown" => Some(0x22),
        "arrowleft" => Some(0x25),
        "arrowup" => Some(0x26),
        "arrowright" => Some(0x27),
        "arrowdown" => Some(0x28),
        "pause" => Some(0x13),
        "printscreen" => Some(0x2C),
        "semicolon" | ";" => Some(0xBA),
        "equal" | "=" => Some(0xBB),
        "comma" | "," => Some(0xBC),
        "minus" | "-" => Some(0xBD),
        "period" | "." => Some(0xBE),
        "slash" | "/" => Some(0xBF),
        "backquote" | "`" => Some(0xC0),
        "bracketleft" | "[" => Some(0xDB),
        "backslash" | "\\" => Some(0xDC),
        "bracketright" | "]" => Some(0xDD),
        "quote" | "'" => Some(0xDE),
        _ => {
            if let Some(num) = k.strip_prefix('f').and_then(|s| s.parse::<u32>().ok()) {
                if (1..=24).contains(&num) {
                    return Some(0x70 + num - 1);
                }
            }
            if let Some(num) = k.strip_prefix("numpad").and_then(|s| s.parse::<u32>().ok()) {
                if num <= 9 {
                    return Some(0x60 + num);
                }
            }
            if k.len() == 1 {
                let ch = k.chars().next().unwrap();
                if ch.is_ascii_alphanumeric() {
                    return Some(ch.to_ascii_uppercase() as u32);
                }
            }
            None
        }
    }
}

pub fn validate_hotkey(mods: &[String], key: &str) -> Option<String> {
    if mods.is_empty() || !mods.iter().all(|m| matches!(m.as_str(), "ctrl" | "alt" | "shift")) {
        return Some("Некорректные модификаторы".to_string());
    }
    if !mods.iter().any(|m| m == "ctrl" || m == "alt") {
        return Some(
            "Нужен модификатор Ctrl или Alt: без него клавиша перехватывается во всех программах"
                .to_string(),
        );
    }
    if vk_code(key).is_none() {
        return Some(format!("Клавиша {:?} не поддерживается", key));
    }
    None
}

pub fn describe_hotkey(hk: &Value) -> String {
    let mods: Vec<String> = hk
        .get("modifiers")
        .and_then(|m| m.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str())
                .map(|m| match m {
                    "ctrl" => "Ctrl".to_string(),
                    "alt" => "Alt".to_string(),
                    "shift" => "Shift".to_string(),
                    o => o.to_string(),
                })
                .collect()
        })
        .unwrap_or_default();
    let key = hk.get("key").and_then(|k| k.as_str()).unwrap_or("space");
    let key_label = if key == "space" || key == " " {
        "Space".to_string()
    } else if key.len() == 1 {
        key.to_uppercase()
    } else {
        let mut c = key.chars();
        match c.next() {
            None => String::new(),
            Some(f) => f.to_uppercase().collect::<String>() + c.as_str(),
        }
    };
    let mut parts = mods;
    parts.push(key_label);
    parts.join("+")
}

fn spawn_hotkey_thread(state: Arc<AppState>) {
    let old_tid = state.hotkey_thread_id.swap(0, Ordering::SeqCst);
    if old_tid != 0 {
        #[cfg(windows)]
        unsafe {
            use windows_sys::Win32::UI::WindowsAndMessaging::{PostThreadMessageW, WM_QUIT};
            let _ = PostThreadMessageW(old_tid as u32, WM_QUIT, 0, 0);
        }
        std::thread::sleep(Duration::from_millis(80));
    }

    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        #[cfg(windows)]
        unsafe {
            use windows_sys::Win32::Foundation::GetLastError;
            use windows_sys::Win32::System::Threading::GetCurrentThreadId;
            use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
                RegisterHotKey, UnregisterHotKey, MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT,
            };
            use windows_sys::Win32::UI::WindowsAndMessaging::{
                DispatchMessageW, GetMessageW, TranslateMessage, MSG, WM_HOTKEY,
            };

            let tid = GetCurrentThreadId();
            state.hotkey_thread_id.store(tid as u64, Ordering::SeqCst);

            let cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
            let hk = cfg
                .get("hotkey")
                .cloned()
                .unwrap_or_else(|| json!({"modifiers": ["ctrl", "alt"], "key": "space"}));

            let parse_flags_vk = |h: &Value| -> (u32, u32) {
                let mut flags = MOD_NOREPEAT;
                if let Some(arr) = h.get("modifiers").and_then(|m| m.as_array()) {
                    for m in arr {
                        match m.as_str() {
                            Some("ctrl") => flags |= MOD_CONTROL,
                            Some("alt") => flags |= MOD_ALT,
                            Some("shift") => flags |= MOD_SHIFT,
                            _ => {}
                        }
                    }
                }
                let vk = vk_code(h.get("key").and_then(|k| k.as_str()).unwrap_or("space"))
                    .unwrap_or(0x20);
                (flags, vk)
            };

            let (mods1, vk1) = parse_flags_vk(&hk);
            if RegisterHotKey(std::ptr::null_mut(), 1, mods1, vk1) == 0 {
                let err = GetLastError();
                let reason = if err == 1409 {
                    "Комбинация уже занята другим приложением."
                } else {
                    "Проверьте комбинацию и разрешения приложения."
                };
                let msg = format!(
                    "Не удалось зарегистрировать основной хоткей {} (код ошибки Win32: {}). {}",
                    describe_hotkey(&hk),
                    err,
                    reason
                );
                state.hotkey_registered.store(false, Ordering::SeqCst);
                if let Ok(mut g) = state.hotkey_error.lock() {
                    *g = Some(msg);
                }
            } else {
                state.hotkey_registered.store(true, Ordering::SeqCst);
                if let Ok(mut g) = state.hotkey_error.lock() {
                    *g = None;
                }
            }

            let hk2 = cfg.get("hotkey_screenshot").cloned().unwrap_or_else(
                || json!({"modifiers": ["ctrl", "alt", "shift"], "key": "space"}),
            );
            let (mods2, vk2) = parse_flags_vk(&hk2);
            let _ = RegisterHotKey(std::ptr::null_mut(), 2, mods2, vk2);

            let _ = tx.send(());

            let mut msg: MSG = std::mem::zeroed();
            while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
                if msg.message == WM_HOTKEY {
                    if msg.wParam == 1 {
                        let _ = state.proxy.send_event(UserEvent::HotkeyMain);
                    } else if msg.wParam == 2 {
                        let _ = state.proxy.send_event(UserEvent::HotkeyScreenshot);
                    }
                }
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }

            let _ = UnregisterHotKey(std::ptr::null_mut(), 1);
            let _ = UnregisterHotKey(std::ptr::null_mut(), 2);
        }
    });
    let _ = rx.recv_timeout(Duration::from_secs(3));
}

fn ask_confirm_blocking(
    state: &Arc<AppState>,
    msg: &str,
    stop_flag: &Arc<AtomicBool>,
    allow_all: bool,
) -> String {
    let id = state.confirm_seq.fetch_add(1, Ordering::SeqCst) + 1;
    let pending = Arc::new(PendingConfirm {
        id,
        result: Mutex::new(None),
        cvar: Condvar::new(),
    });
    if let Ok(mut g) = state.pending_confirm.lock() {
        *g = Some(pending.clone());
    }

    let safe_msg = serde_json::to_string(msg).unwrap_or_else(|_| "\"\"".to_string());
    state.js(format!(
        "window.showConfirm({}, {{allowAll: {}}}).then(r => window.pywebview.api.confirm_action(r, {}))",
        safe_msg, allow_all, id
    ));

    let deadline = Instant::now() + Duration::from_secs(120);
    let mut guard = pending.result.lock().unwrap();
    let answer = loop {
        if let Some(ref res) = *guard {
            break res.clone();
        }
        if stop_flag.load(Ordering::SeqCst) || Instant::now() > deadline {
            state.js("window.cancelConfirm && window.cancelConfirm()");
            break "false".to_string();
        }
        let (g, _) = pending
            .cvar
            .wait_timeout(guard, Duration::from_millis(250))
            .unwrap();
        guard = g;
    };
    drop(guard);

    if let Ok(mut g) = state.pending_confirm.lock() {
        if g.as_ref().map(|p| p.id) == Some(id) {
            *g = None;
        }
    }
    answer
}

fn save_history(cfg: &Value, messages: &[Value], stats: &Value) {
    if !cfg
        .get("history_enabled")
        .and_then(|v| v.as_bool())
        .unwrap_or(true)
    {
        return;
    }
    let db_path = config::history_db();
    let Ok(conn) = Connection::open(db_path) else {
        return;
    };
    let _ = conn.execute(
        "CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, ts REAL, messages TEXT, stats TEXT)",
        [],
    );
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let msgs_str = serde_json::to_string(messages).unwrap_or_default();
    let stats_str = serde_json::to_string(stats).unwrap_or_default();
    let _ = conn.execute(
        "INSERT INTO history (ts, messages, stats) VALUES (?1, ?2, ?3)",
        params![ts, msgs_str, stats_str],
    );
    let max_d = cfg
        .get("history_max_dialogs")
        .and_then(|v| v.as_i64())
        .unwrap_or(50);
    let _ = conn.execute(
        "DELETE FROM history WHERE id NOT IN (SELECT id FROM history ORDER BY ts DESC LIMIT ?1)",
        params![max_d],
    );
}

fn build_messages(
    screenshot: &dyn Fn(&str) -> Option<String>,
    cfg: &Value,
    text: &str,
    chips: &[Value],
) -> Vec<Value> {
    let mut ctx_blocks = Vec::new();
    let mut image_payloads = Vec::new();
    let mut image_names = Vec::new();
    let mut image_errors = Vec::new();
    let mut selected_folders = Vec::new();
    let image_exts = [
        ".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp",
    ];
    let max_side = cfg
        .get("image_max_side")
        .and_then(|v| v.as_u64())
        .unwrap_or(1280) as u32;
    let context_budget = context_budget_chars(cfg);

    for chip in chips {
        let chip_type = chip.get("type").and_then(|v| v.as_str()).unwrap_or("none");
        if chip_type == "none" {
            continue;
        }
        let items = chip
            .get("items")
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default();

        if chip_type == "files" {
            let mut regular_files = Vec::new();
            for item in items {
                let path = item.as_str().unwrap_or("").to_string();
                let p = Path::new(&path);
                if p.is_dir() {
                    selected_folders.push(tools::resolve_path(&path).to_string_lossy().to_string());
                }
                let ext = p
                    .extension()
                    .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
                    .unwrap_or_default();
                if !image_exts.contains(&ext.as_str()) {
                    regular_files.push(Value::String(path));
                    continue;
                }
                let fname = p
                    .file_name()
                    .unwrap_or_default()
                    .to_string_lossy()
                    .to_string();
                if image_payloads.len() >= 8 {
                    image_errors.push(format!("{}: можно приложить не более 8 изображений", fname));
                    continue;
                }
                match encode_image_for_ollama(&path, max_side) {
                    Ok(b64) => {
                        image_payloads.push(Value::String(b64));
                        image_names.push(fname);
                    }
                    Err(e) => image_errors.push(format!("{}: {}", fname, e)),
                }
            }
            if !regular_files.is_empty() {
                let info = context::ContextInfo {
                    ctx_type: "files".to_string(),
                    summary: chip
                        .get("summary")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string(),
                    items: regular_files,
                    ..Default::default()
                };
                let block = context::context_to_prompt_block(&info, Some(context_budget));
                if !block.is_empty() {
                    ctx_blocks.push(block);
                }
            }
            continue;
        }

        let info = context::ContextInfo {
            ctx_type: chip_type.to_string(),
            summary: chip
                .get("summary")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            items,
            ..Default::default()
        };
        let block = context::context_to_prompt_block(&info, Some(context_budget));
        if !block.is_empty() {
            ctx_blocks.push(block);
        }

        if chip_type == "screenshot" {
            let b64 = chip
                .get("screenshot_b64")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
                .or_else(|| {
                    let cid = chip.get("id").and_then(|v| v.as_str())?;
                    screenshot(cid)
                });
            if let Some(s) = b64 {
                image_payloads.push(Value::String(s));
                image_names.push("снимок экрана".to_string());
            }
        }
    }

    let mut content_parts = Vec::new();
    if !image_names.is_empty() {
        content_parts.push(format!(
            "Прикреплённые изображения ({}) переданы модели как визуальные данные. Проанализируй само изображение; не ищи его в файловой системе и не читай как текст.",
            image_names.join(", ")
        ));
    }
    if !image_errors.is_empty() {
        content_parts.push(format!(
            "Не удалось открыть некоторые изображения: {}",
            image_errors.join("; ")
        ));
    }
    content_parts.extend(ctx_blocks);
    content_parts.push(text.to_string());

    let base_prompt = cfg
        .get("system_prompt")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let mut sys_prompt = extension_library::append_prompt_skills(base_prompt, cfg);

    if !image_payloads.is_empty() {
        sys_prompt.push_str(" Если в сообщении приложены изображения, анализируй их визуально по вложенным данным; не используй файловые инструменты для поиска или чтения этих изображений.");
    }
    if !selected_folders.is_empty() {
        sys_prompt.push_str(&format!(
            "\n\nПользователь явно выбрал для работы следующие папки:\n{}\nЧтение, перечисление и анализ содержимого этих папок и их файлов полностью разрешены. Дерево папки и начало содержимого файлов уже приложены в блоке контекста — отвечай по ним. Если нужного файла или подробностей там нет, вызови read_text_file или list_dir. Отвечай на вопросы о файлах и содержимом папки прямо и информативно. ",
            selected_folders.join("\n")
        ));
        if cfg
            .get("tools_modify_enabled")
            .and_then(|v| v.as_bool())
            .unwrap_or(false)
        {
            sys_prompt.push_str(concat!(
                "Инструменты изменения файлов включены. ",
                "ВАЖНО: Никогда не говори пользователю, что ты создал, переместил или удалил файл/папку просто текстом! ",
                "Чтобы реально выполнить действие на диске, ты ОБЯЗАН вызвать соответствующий инструмент: ",
                "переместить или переименовать файл/папку — move_file(src, dst); ",
                "создать одну папку — create_folder(path); несколько папок — create_folders(paths=[...]); ",
                "создать один текстовый файл — write_text_file(path, content); ",
                "создать несколько файлов или изменить существующие — ОДИН вызов write_text_files(files=[{path, content}, ...]), для изменения существующих добавь overwrite=true; ",
                "вписать случайные числа в файлы папки — fill_random_numbers(path, min, max), числа сам не придумывай; ",
                "разложить файлы по папкам, названным содержимым файлов, — sort_files_by_content(path); ",
                "разложить по типам (документы, видео…) — sort_files_by_type(path); ",
                "Если просят отсортировать, но непонятно, по какому признаку, — не сортируй, а коротко спроси. ",
                "удалить в Корзину — delete_to_recycle_bin(paths=[...]). ",
                "Если нужно создать новую общую папку и переместить в неё папки/файлы — сначала вызови create_folder, а затем move_file для каждого объекта. ",
                "Пути всегда указывай полные (например, C:\\Users\\...\\Desktop\\Папка).",
            ));
        } else {
            sys_prompt.push_str("Инструменты чтения работают в полном объёме. Однако операции модификации файлов (сортировка, перемещение, удаление) сейчас выключены в настройках безопасности. Если пользователь попросит изменить, переместить, удалить или рассортировать файлы, вежливо объясни, что для изменения файлов требуется включить «Разрешить инструменты изменения файлов» в разделе «Безопасность».");
        }
    }

    let joined_content = content_parts
        .into_iter()
        .filter(|p| !p.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n");

    let mut user_msg = json!({
        "role": "user",
        "content": joined_content
    });

    let words = requests::own_words(text);
    user_msg["contextai_limits"] = requests::limits(&words);
    let target_folder =
        find_folder_in_text(&words).or_else(|| selected_folders.first().cloned());
    if let Some(folder) = target_folder {
        if let Some(request) = requests::detect_sort(&words) {
            user_msg["contextai_action"] = request.action(&folder);
        } else if requests::needs_criterion(&words) {
            user_msg["contextai_action"] = json!({"name": "ask_criterion", "args": {}});
        }
    }

    if !image_payloads.is_empty() {
        user_msg["images"] = Value::Array(image_payloads);
    }

    vec![
        json!({"role": "system", "content": sys_prompt}),
        user_msg,
    ]
}

fn start_send_message(
    state: Arc<AppState>,
    text: String,
    context_chips: Vec<Value>,
    deep_thinking: Option<bool>,
    disable_tools: bool,
    display_text: Option<String>,
    saveable: bool,
) {
    if text.trim().is_empty() {
        return;
    }

    let mut agent_cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
    let saved_screenshot = |id: &str| {
        let chips = state.context_chips.lock().ok()?;
        chips.get(id).and_then(|c| c.screenshot_b64.clone())
    };
    let messages = build_messages(&saved_screenshot, &agent_cfg, &text, &context_chips);

    let start_info = json!({
        "title": display_text,
        "saveable": saveable
    });
    state.js(format!(
        "window.onGenerationStart && window.onGenerationStart({})",
        start_info
    ));

    let mut active_paths: Vec<Value> = Vec::new();
    let mut push_unique = |s: &str| {
        let v = Value::String(s.to_string());
        if !active_paths.contains(&v) {
            active_paths.push(v);
        }
    };

    for chip in &context_chips {
        if let Some(arr) = chip.get("items").and_then(|i| i.as_array()) {
            for item in arr {
                if let Some(s) = item.as_str() {
                    push_unique(s);
                } else if let Some(p) = item.get("path").and_then(|x| x.as_str()) {
                    push_unique(p);
                }
            }
        }
    }
    if let Ok(chips_guard) = state.context_chips.lock() {
        for c in chips_guard.values() {
            for item in &c.items {
                if let Some(s) = item.as_str() {
                    push_unique(s);
                }
            }
        }
    }
    if let Some(act_path) = messages
        .last()
        .and_then(|m| m.get("contextai_action"))
        .and_then(|a| a["args"].get("path"))
        .and_then(|p| p.as_str())
    {
        push_unique(act_path);
    }

    agent_cfg["active_context_paths"] = Value::Array(active_paths);
    if let Some(dt) = deep_thinking {
        agent_cfg["deep_thinking"] = json!(dt);
    }
    if disable_tools {
        agent_cfg["disable_tools"] = json!(true);
    }

    let mut ag = agent::Agent::new(agent_cfg.clone());
    let stop_flag = ag.stop_flag.clone();
    if let Ok(mut g) = state.current_stop_flag.lock() {
        *g = Some(stop_flag.clone());
    }

    std::thread::spawn(move || {
        let token_buffer = std::cell::RefCell::new(String::new());
        let mut last_flush = Instant::now();
        let mut approve_all_creation = false;

        let st_tok = state.clone();
        let st_think = state.clone();
        let st_tool = state.clone();
        let st_done = state.clone();
        let st_err = state.clone();
        let msgs_for_hist = messages.clone();

        ag.stream_chat(
            messages,
            |t| {
                let mut buf = token_buffer.borrow_mut();
                buf.push_str(t);
                if last_flush.elapsed() >= Duration::from_millis(33) {
                    let safe = serde_json::to_string(&*buf).unwrap_or_else(|_| "\"\"".to_string());
                    buf.clear();
                    last_flush = Instant::now();
                    st_tok.js(format!("window.onToken && window.onToken({})", safe));
                }
            },
            |th| {
                let safe = serde_json::to_string(th).unwrap_or_else(|_| "\"\"".to_string());
                st_think.js(format!("window.onThink && window.onThink({})", safe));
            },
            |name, args, is_user_action| {
                if name.starts_with("skill_") || name.starts_with("mcp_") {
                    let mut preview =
                        serde_json::to_string_pretty(args).unwrap_or_else(|_| "{}".to_string());
                    if preview.chars().count() > 800 {
                        preview = format!("{}…", preview.chars().take(800).collect::<String>());
                    }
                    let msg = format!(
                        "Модель хочет вызвать инструмент расширения «{}».\nАргументы:\n{}\n\nРазрешить?",
                        name, preview
                    );
                    let ans = ask_confirm_blocking(&st_tool, &msg, &stop_flag, false);
                    if ans != "true" && ans != "all" {
                        return json!({"ok": false, "data": "Действие отменено пользователем."});
                    }
                    return extensions::execute_extension_tool(name, args);
                }

                let is_creation = tools::is_creation(name, args);
                let mut tool_cfg = agent_cfg.clone();
                let mut force_prefix = String::new();
                if matches!(name, "sort_files_by_type" | "sort_files_by_content")
                    && is_user_action
                    && !tool_cfg
                        .get("tools_modify_enabled")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false)
                {
                    tool_cfg["tools_modify_enabled"] = json!(true);
                    force_prefix = "Изменение файлов выключено в настройках — разрешить только эту операцию?\n\n".to_string();
                }

                let needs_confirm = tools::tool_needs_confirm(name);
                let res = if needs_confirm {
                    tools::execute_tool(
                        name,
                        args,
                        &mut tool_cfg,
                        Some(|cmsg: &str| {
                            if is_creation && approve_all_creation {
                                return true;
                            }
                            let full_msg = format!("{}{}", force_prefix, cmsg);
                            let ans =
                                ask_confirm_blocking(&st_tool, &full_msg, &stop_flag, is_creation);
                            if ans == "all" {
                                approve_all_creation = true;
                                true
                            } else {
                                ans == "true"
                            }
                        }),
                    )
                } else {
                    tools::execute_tool::<fn(&str) -> bool>(name, args, &mut tool_cfg, None)
                };

                if name == "install_extension_from_library"
                    && res.get("ok").and_then(|v| v.as_bool()) == Some(true)
                {
                    if let Ok(mut g) = st_tool.cfg.lock() {
                        *g = config::load();
                    }
                    st_tool.js("window.refreshSettings && window.refreshSettings()");
                }
                res
            },
            |stats| {
                let mut buf = token_buffer.borrow_mut();
                if !buf.is_empty() {
                    let safe = serde_json::to_string(&*buf).unwrap_or_else(|_| "\"\"".to_string());
                    buf.clear();
                    st_done.js(format!("window.onToken && window.onToken({})", safe));
                }
                st_done.js(format!(
                    "window.onGenerationDone && window.onGenerationDone({})",
                    stats
                ));
                if let Ok(mut g) = st_done.current_stop_flag.lock() {
                    *g = None;
                }
                let curr_cfg = st_done.cfg.lock().map(|g| g.clone()).unwrap_or_default();
                save_history(&curr_cfg, &msgs_for_hist, &stats);
            },
            |err_msg| {
                let mut buf = token_buffer.borrow_mut();
                if !buf.is_empty() {
                    let safe = serde_json::to_string(&*buf).unwrap_or_else(|_| "\"\"".to_string());
                    buf.clear();
                    st_err.js(format!("window.onToken && window.onToken({})", safe));
                }
                let safe_err =
                    serde_json::to_string(err_msg).unwrap_or_else(|_| "\"\"".to_string());
                st_err.js(format!(
                    "window.onGenerationError && window.onGenerationError({})",
                    safe_err
                ));
                if let Ok(mut g) = st_err.current_stop_flag.lock() {
                    *g = None;
                }
            },
        );
    });
}

fn run_quick_command(
    state: &Arc<AppState>,
    cmd: &Value,
    chips: &[(String, context::ContextInfo)],
) -> Value {
    let mut prompt = cmd
        .get("prompt")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
    let budget = context_budget_chars(&cfg);

    let mut ctx_text = String::new();
    let mut selection_text = String::new();
    let mut file_paths = Vec::new();
    let mut context_payloads = Vec::new();

    for (chip_id, info) in chips {
        ctx_text.push_str(&context::context_to_prompt_block(info, Some(budget)));
        context_payloads.push(json!({
            "id": chip_id,
            "type": info.ctx_type,
            "summary": info.summary,
            "items": info.items,
            "truncated": info.truncated,
            "screenshot_b64": info.screenshot_b64,
            "window_title": info.window_title,
            "process_name": info.process_name
        }));
        if info.ctx_type == "text" {
            for item in &info.items {
                if let Some(c) = item.get("content").and_then(|v| v.as_str()) {
                    if !selection_text.is_empty() {
                        selection_text.push('\n');
                    }
                    selection_text.push_str(c);
                }
            }
        }
        if info.ctx_type == "files" {
            for item in &info.items {
                if let Some(s) = item.as_str() {
                    file_paths.push(s.to_string());
                }
            }
        }
    }

    if prompt.contains("{files_content}") {
        if file_paths.is_empty() {
            return json!({
                "ok": false,
                "error": format!("Для «{}» выберите файлы или папку.", cmd.get("name").and_then(|v| v.as_str()).unwrap_or("команды"))
            });
        }
        let (block, count) = context::build_annotation_block(&file_paths);
        if count == 0 {
            return json!({"ok": false, "error": "В выбранном нет файлов для аннотации."});
        }
        prompt = prompt.replace("{files_content}", &block);
        context_payloads.clear();
    }

    prompt = prompt.replace("{context}", &ctx_text);
    let sel_rep = if !selection_text.is_empty() {
        &selection_text
    } else {
        &ctx_text
    };
    prompt = prompt.replace("{selection}", sel_rep);
    prompt = prompt
        .replace("{files}", &file_paths.join("\n"))
        .trim()
        .to_string();

    if prompt.is_empty() {
        return json!({
            "ok": false,
            "error": format!("У команды «{}» не задан текст запроса.", cmd.get("name").and_then(|v| v.as_str()).unwrap_or("Без названия"))
        });
    }

    let mut save_dir = None;
    if cmd
        .get("saveable")
        .and_then(|v| v.as_bool())
        .unwrap_or(false)
        && !file_paths.is_empty()
    {
        let first = PathBuf::from(&file_paths[0]);
        let dir = if first.is_dir() {
            first
        } else {
            first.parent().unwrap_or(&first).to_path_buf()
        };
        save_dir = Some(dir.to_string_lossy().to_string());
    }
    let is_saveable = save_dir.is_some();
    if let Ok(mut g) = state.last_save_dir.lock() {
        *g = save_dir;
    }

    let deep_thinking = cmd
        .get("deep_thinking")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let disable_tools = cmd.get("tools").and_then(|v| v.as_bool()) == Some(false);
    let display_text = cmd
        .get("name")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());

    start_send_message(
        state.clone(),
        prompt,
        context_payloads,
        Some(deep_thinking),
        disable_tools,
        display_text,
        is_saveable,
    );
    json!({"ok": true})
}

fn show_with_paths(state: &Arc<AppState>, paths: &[String]) -> Option<Value> {
    let _ = state.proxy.send_event(UserEvent::ShowWindow);
    if paths.is_empty() {
        return None;
    }
    if state.needs_setup.load(Ordering::SeqCst) {
        if let Ok(mut g) = state.pending_paths.lock() {
            for p in paths {
                if !g.contains(p) {
                    g.push(p.clone());
                }
            }
        }
        return None;
    }

    let mut valid_paths = Vec::new();
    let mut invalid_paths = Vec::new();
    for p in paths {
        let resolved = tools::resolve_path(p);
        if resolved.exists() {
            valid_paths.push(resolved.to_string_lossy().to_string());
        } else {
            invalid_paths.push(p.clone());
        }
    }

    if !invalid_paths.is_empty() {
        let inv_str: Vec<String> = invalid_paths
            .iter()
            .take(2)
            .map(|x| {
                Path::new(x)
                    .file_name()
                    .unwrap_or_default()
                    .to_string_lossy()
                    .to_string()
            })
            .collect();
        state.toast(&format!("Путь не найден: {}", inv_str.join(", ")));
    }

    if valid_paths.is_empty() {
        return None;
    }

    let chip_id = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos().to_string())
        .unwrap_or_else(|_| "1".to_string());
    let count = valid_paths.len();
    let summary = if count == 1 {
        Path::new(&valid_paths[0])
            .file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_else(|| valid_paths[0].clone())
    } else {
        format!("{} файла(ов)", count)
    };

    let items_val: Vec<Value> = valid_paths.iter().cloned().map(Value::String).collect();
    let ctx_info = context::ContextInfo {
        id: chip_id.clone(),
        ctx_type: "files".to_string(),
        summary: summary.clone(),
        items: items_val.clone(),
        truncated: false,
        ..Default::default()
    };
    if let Ok(mut g) = state.context_chips.lock() {
        g.insert(chip_id.clone(), ctx_info);
    }

    let ctx_dict = json!({
        "id": chip_id,
        "type": "files",
        "summary": summary,
        "items": items_val,
        "truncated": false
    });
    state.js(format!("window.onContext && window.onContext({})", ctx_dict));
    Some(ctx_dict)
}

fn handle_launch_request(state: &Arc<AppState>, paths: Vec<String>, run: Option<String>) {
    if state.needs_setup.load(Ordering::SeqCst) {
        if let Ok(mut g) = state.pending_paths.lock() {
            for p in paths {
                if !g.contains(&p) {
                    g.push(p);
                }
            }
        }
        if run.is_some() {
            if let Ok(mut g) = state.pending_run.lock() {
                *g = run;
            }
        }
        let _ = state.proxy.send_event(UserEvent::ShowWindow);
        return;
    }

    let chip = if !paths.is_empty() {
        show_with_paths(state, &paths)
    } else {
        let _ = state.proxy.send_event(UserEvent::ShowWindow);
        None
    };

    let Some(run_id) = run.filter(|r| !r.is_empty() && r != "ask") else {
        return;
    };

    let cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
    let cmd = cfg
        .get("quick_commands")
        .and_then(|v| v.as_array())
        .and_then(|arr| {
            arr.iter()
                .find(|c| c.get("id").and_then(|i| i.as_str()) == Some(&run_id))
                .cloned()
        });

    let Some(cmd) = cmd else {
        state.toast(&format!("Действие «{}» не найдено в быстрых командах.", run_id));
        return;
    };
    if chip.is_none() && !paths.is_empty() {
        return;
    }

    let mut chips = Vec::new();
    if let Some(c) = chip {
        if let Some(cid) = c.get("id").and_then(|v| v.as_str()) {
            if let Some(info) = state
                .context_chips
                .lock()
                .ok()
                .and_then(|g| g.get(cid).cloned())
            {
                chips.push((cid.to_string(), info));
            }
        }
    }

    let res = run_quick_command(state, &cmd, &chips);
    if res.get("ok").and_then(|v| v.as_bool()) != Some(true) {
        let err = res
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("Не удалось выполнить действие.");
        state.toast(err);
    }
}

fn trigger_setup(state: Arc<AppState>) {
    std::thread::spawn(move || {
        let mut cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
        let mut last_js = Instant::now() - Duration::from_secs(1);
        let st_prog = state.clone();
        let st_done = state.clone();

        ollama_manager::run_setup(
            &mut cfg,
            |s| {
                if !(s.done || s.error.is_some())
                    && last_js.elapsed() < Duration::from_millis(120)
                {
                    return;
                }
                last_js = Instant::now();
                let data = json!({
                    "steps": s.steps,
                    "done": s.done,
                    "error": s.error
                });
                st_prog.js(format!(
                    "window.onSetupProgress && window.onSetupProgress({})",
                    data
                ));
            },
            |new_cfg| {
                if let Ok(mut g) = st_done.cfg.lock() {
                    *g = new_cfg.clone();
                }
                st_done.needs_setup.store(false, Ordering::SeqCst);
                let paths = st_done
                    .pending_paths
                    .lock()
                    .map(|mut g| std::mem::take(&mut *g))
                    .unwrap_or_default();
                let run = st_done
                    .pending_run
                    .lock()
                    .map(|mut g| g.take())
                    .unwrap_or(None);
                if !paths.is_empty() || run.is_some() {
                    let _ = st_done
                        .proxy
                        .send_event(UserEvent::LaunchRequest(paths, run));
                }
            },
            |_| {},
        );
    });
}

fn paste_to_source_window(source_hwnd: isize, text: &str) {
    let old = context::get_clipboard_text();
    context::set_clipboard_text(text);

    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
            keybd_event, KEYEVENTF_KEYUP, VK_CONTROL,
        };
        use windows_sys::Win32::UI::WindowsAndMessaging::SetForegroundWindow;
        if source_hwnd != 0 {
            SetForegroundWindow(source_hwnd as _);
            std::thread::sleep(Duration::from_millis(50));
        }
        const VK_V: u8 = 0x56;
        keybd_event(VK_CONTROL as u8, 0, 0, 0);
        keybd_event(VK_V, 0, 0, 0);
        keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0);
        keybd_event(VK_CONTROL as u8, 0, KEYEVENTF_KEYUP, 0);
        std::thread::sleep(Duration::from_millis(100));
    }

    if let Some(prev) = old {
        context::set_clipboard_text(&prev);
    }
}

fn handle_ipc_call(state: &Arc<AppState>, method: &str, args: &[Value]) -> Value {
    match method {
        "get_initial_state" => {
            state.ui_ready.store(true, Ordering::SeqCst);
            let cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
            let notice = state.startup_notice.lock().ok().and_then(|mut g| g.take());
            let wl = cfg
                .get("whitelist_roots")
                .and_then(|v| v.as_array())
                .filter(|a| !a.is_empty())
                .cloned()
                .unwrap_or_else(|| {
                    config::get_whitelist_defaults()
                        .into_iter()
                        .map(Value::String)
                        .collect()
                });
            let needs_setup =
                !config::config_file().exists() || state.needs_setup.load(Ordering::SeqCst);
            json!({
                "startup_notice": notice,
                "model": cfg.get("model").and_then(|v| v.as_str()).unwrap_or("qwen3-vl:2b"),
                "animations": cfg.get("animations").and_then(|v| v.as_bool()).unwrap_or(true),
                "theme": cfg.get("theme").and_then(|v| v.as_str()).unwrap_or("system"),
                "deep_thinking": cfg.get("deep_thinking").and_then(|v| v.as_bool()).unwrap_or(false),
                "see_window_default": cfg.get("see_window_default").and_then(|v| v.as_bool()).unwrap_or(false),
                "capabilities": cfg.get("capabilities").cloned().unwrap_or_else(|| json!({})),
                "quick_commands": cfg.get("quick_commands").cloned().unwrap_or_else(|| json!([])),
                "needs_setup": needs_setup,
                "whitelist_roots": wl
            })
        }
        "send_message" => {
            let text = args
                .first()
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let chips = args
                .get(1)
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default();
            start_send_message(state.clone(), text, chips, None, false, None, false);
            Value::Null
        }
        "stop_generation" => {
            if let Ok(g) = state.current_stop_flag.lock() {
                if let Some(ref flag) = *g {
                    flag.store(true, Ordering::SeqCst);
                }
            }
            Value::Null
        }
        "confirm_action" => {
            let approved = args.first().cloned().unwrap_or(Value::Bool(false));
            let cid = args.get(1).and_then(|v| v.as_u64());
            let ans = if approved.as_str() == Some("all") {
                "all".to_string()
            } else if approved.as_bool() == Some(true) {
                "true".to_string()
            } else {
                "false".to_string()
            };
            if let Ok(g) = state.pending_confirm.lock() {
                if let Some(ref pending) = *g {
                    if cid.is_none() || cid == Some(pending.id) {
                        if let Ok(mut r) = pending.result.lock() {
                            *r = Some(ans);
                            pending.cvar.notify_all();
                        }
                    }
                }
            }
            Value::Null
        }
        "set_deep_thinking" => {
            let enabled = args.first().and_then(|v| v.as_bool()).unwrap_or(false);
            if let Ok(mut g) = state.cfg.lock() {
                g["deep_thinking"] = json!(enabled);
                let _ = config::save(&g);
            }
            json!({"ok": true, "enabled": enabled})
        }
        "set_see_window" => {
            let enabled = args.first().and_then(|v| v.as_bool()).unwrap_or(false);
            if let Ok(mut g) = state.cfg.lock() {
                g["see_window_default"] = json!(enabled);
                let _ = config::save(&g);
            }
            json!({"ok": true, "enabled": enabled})
        }
        "set_pinned" => {
            let pinned = args.first().and_then(|v| v.as_bool()).unwrap_or(false);
            state.pinned.store(pinned, Ordering::SeqCst);
            Value::Null
        }
        "hide_window" => {
            if !state.pinned.load(Ordering::SeqCst) {
                let _ = state.proxy.send_event(UserEvent::HideWindow);
            }
            Value::Null
        }
        "on_window_blur" => {
            // Do not auto-hide on focus loss unless user explicitly triggered hide via Escape or X button,
            // or if hide_on_focus_loss is enabled AND the window has been open for more than 3 seconds.
            Value::Null
        }
        "start_drag" => {
            let _ = state.proxy.send_event(UserEvent::StartDrag);
            Value::Null
        }
        "start_resize" => {
            let _ = state.proxy.send_event(UserEvent::StartResize);
            Value::Null
        }
        "resize_window" => {
            let w = args.first().and_then(|v| v.as_u64()).unwrap_or(0) as u32;
            let h = args.get(1).and_then(|v| v.as_u64()).unwrap_or(0) as u32;
            let _ = state.proxy.send_event(UserEvent::ResizeWindow(w, h));
            Value::Null
        }
        "get_window_position" => {
            let (x, y) = state.window_pos.lock().map(|g| *g).unwrap_or((340, 200));
            json!({"x": x, "y": y})
        }
        "move_window" => {
            let x = args.first().and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let y = args.get(1).and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let _ = state.proxy.send_event(UserEvent::MoveWindow(x, y));
            Value::Null
        }
        "retry_setup" => {
            trigger_setup(state.clone());
            Value::Null
        }
        "get_settings" => {
            let mut settings = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
            let cmds = settings
                .get("quick_commands")
                .and_then(|v| v.as_array())
                .cloned();
            let status = context_menu::check_status(cmds.as_deref());
            settings["context_menu_enabled"] = status["all_installed"].clone();
            settings
        }
        "get_extension_status" => extensions::get_extension_status(),
        "win11_menu_status" => win11_menu::status(),
        // Какая именно копия запущена: в dist, release и debug лежат разные exe.
        "get_app_info" => {
            let exe = env::current_exe().unwrap_or_default();
            let built = fs::metadata(&exe)
                .and_then(|m| m.modified())
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_millis() as u64);
            json!({
                "version": env!("CARGO_PKG_VERSION"),
                "exe": exe.to_string_lossy(),
                "built_ms": built,
            })
        }
        "win11_menu_action" => {
            let install = args.first().and_then(|v| v.as_bool()).unwrap_or(false);
            let st = state.clone();
            // Скрипт ждёт ответа на запрос администратора — не держим окно.
            std::thread::spawn(move || {
                let message = match win11_menu::run(install) {
                    Ok(text) | Err(text) => text,
                };
                st.toast(&message);
                st.js("window.onWin11MenuChanged && window.onWin11MenuChanged()".to_string());
            });
            json!({"ok": true})
        }
        "choose_extension_library_folder" => {
            if let Some(folder) = rfd::FileDialog::new().pick_folder() {
                json!({"status": "selected", "path": folder.to_string_lossy()})
            } else {
                json!({"status": "cancelled"})
            }
        }
        "set_setting" => {
            let key = args.first().and_then(|v| v.as_str()).unwrap_or("");
            let value = args.get(1).cloned().unwrap_or(Value::Null);
            if key == "extension_library_path" {
                let p = value.as_str().unwrap_or("");
                if !Path::new(p).is_dir() {
                    return json!({"ok": false, "error": "Указанная папка не найдена"});
                }
            }
            let mut cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
            let prev_cfg = cfg.clone();
            cfg[key] = value.clone();

            let res: Result<(), String> = (|| {
                match key {
                    "autostart" => set_autostart(value.as_bool().unwrap_or(false))?,
                    "context_menu_enabled" => {
                        let cmds = cfg.get("quick_commands").and_then(|v| v.as_array()).cloned();
                        let ok = if value.as_bool().unwrap_or(false) {
                            context_menu::install(cmds.as_deref()).0
                        } else {
                            context_menu::uninstall().0
                        };
                        if !ok {
                            return Err(
                                "Не удалось полностью изменить контекстное меню Проводника"
                                    .to_string(),
                            );
                        }
                    }
                    "quick_commands" => {
                        let old = prev_cfg
                            .get("quick_commands")
                            .and_then(|v| v.as_array())
                            .cloned();
                        if context_menu::check_status(old.as_deref())["installed_count"]
                            .as_u64()
                            .unwrap_or(0)
                            > 0
                        {
                            let new_cmds = value.as_array().cloned();
                            let _ = context_menu::install(new_cmds.as_deref());
                        }
                    }
                    "auto_hardware" => {
                        let mode = if value.as_bool().unwrap_or(true) {
                            "auto"
                        } else {
                            "manual"
                        };
                        apply_hardware_mode(&mut cfg, mode)?;
                    }
                    "hardware_mode" => {
                        apply_hardware_mode(&mut cfg, value.as_str().unwrap_or("auto"))?;
                    }
                    "num_ctx" | "keep_alive" => {
                        if !cfg
                            .get("auto_hardware")
                            .and_then(|v| v.as_bool())
                            .unwrap_or(true)
                        {
                            if !cfg.get("profile").map_or(false, |p| p.is_object()) {
                                cfg["profile"] = json!({});
                            }
                            cfg["profile"][key] = value.clone();
                        }
                    }
                    _ => {}
                }
                config::save(&cfg).map_err(|e| e.to_string())
            })();

            match res {
                Ok(_) => {
                    if let Ok(mut g) = state.cfg.lock() {
                        *g = cfg;
                    }
                    if key == "quick_commands" {
                        if let Err(e) =
                            win11_menu::write_menu(value.as_array().map(|v| v.as_slice()))
                        {
                            state.toast(&format!("Меню Windows 11 не обновлено: {}", e));
                        }
                    }
                    if key == "animations" {
                        let b = value.as_bool().unwrap_or(true);
                        state.js(format!(
                            "window.applyAnimationPreference && window.applyAnimationPreference({})",
                            b
                        ));
                    }
                    json!({"ok": true, "key": key, "value": value})
                }
                Err(e) => json!({"ok": false, "error": e}),
            }
        }
        "reset_system_prompt" => {
            let def = config::default_config()["system_prompt"]
                .as_str()
                .unwrap_or("")
                .to_string();
            if let Ok(mut g) = state.cfg.lock() {
                g["system_prompt"] = json!(def);
                let _ = config::save(&g);
            }
            Value::String(def)
        }
        "set_model" => {
            let model = args.first().and_then(|v| v.as_str()).unwrap_or("");
            let port = state
                .cfg
                .lock()
                .map(|g| g.get("ollama_port").and_then(|v| v.as_u64()).unwrap_or(11434) as u16)
                .unwrap_or(11434);
            let caps = ollama_manager::get_capabilities(model, port);
            if let Ok(mut g) = state.cfg.lock() {
                g["model"] = json!(model);
                g["capabilities"] = caps.clone();
                let _ = config::save(&g);
            }
            state.js(format!(
                "window.updateModelCapabilities && window.updateModelCapabilities({})",
                caps
            ));
            json!({"ok": true, "model": model, "capabilities": caps})
        }
        "list_models" => {
            let port = state
                .cfg
                .lock()
                .map(|g| g.get("ollama_port").and_then(|v| v.as_u64()).unwrap_or(11434) as u16)
                .unwrap_or(11434);
            Value::Array(ollama_manager::list_models(port))
        }
        "pull_model" => {
            let model = args
                .first()
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let port = state
                .cfg
                .lock()
                .map(|g| g.get("ollama_port").and_then(|v| v.as_u64()).unwrap_or(11434) as u16)
                .unwrap_or(11434);
            let st = state.clone();
            std::thread::spawn(move || {
                let st_p = st.clone();
                let ok = ollama_manager::pull_model(&model, port, move |status, _| {
                    st_p.toast(status);
                });
                let msg = if ok {
                    format!("Модель {} загружена", model)
                } else {
                    format!("Ошибка загрузки {}", model)
                };
                st.toast(&msg);
            });
            Value::Null
        }
        "delete_model" => {
            let model = args.first().and_then(|v| v.as_str()).unwrap_or("");
            let port = state
                .cfg
                .lock()
                .map(|g| g.get("ollama_port").and_then(|v| v.as_u64()).unwrap_or(11434) as u16)
                .unwrap_or(11434);
            Value::Bool(ollama_manager::delete_model(model, port))
        }
        "import_gguf" => {
            if let Some(file) = rfd::FileDialog::new()
                .add_filter("Файлы GGUF", &["gguf"])
                .pick_file()
            {
                json!({"status": "selected", "path": file.to_string_lossy()})
            } else {
                json!({"status": "cancelled"})
            }
        }
        "confirm_import_gguf" => {
            let gguf_path = args
                .first()
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let model_name = args
                .get(1)
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string();
            let src = PathBuf::from(&gguf_path);
            if src.extension().and_then(|e| e.to_str()).map(|s| s.to_lowercase())
                != Some("gguf".to_string())
                || !src.is_file()
            {
                state.toast("Выберите существующий файл .gguf");
                return Value::Null;
            }
            if model_name.is_empty() || model_name.chars().any(|c| c.is_whitespace()) {
                state.toast("Укажите имя модели без пробелов");
                return Value::Null;
            }
            let port = state
                .cfg
                .lock()
                .map(|g| g.get("ollama_port").and_then(|v| v.as_u64()).unwrap_or(11434) as u16)
                .unwrap_or(11434);
            let st = state.clone();
            std::thread::spawn(move || {
                let ok = ollama_manager::import_gguf(&src.to_string_lossy(), &model_name, port);
                if ok {
                    st.toast(&format!("Модель {} импортирована", model_name));
                } else {
                    st.toast(&format!("Не удалось импортировать {}", model_name));
                }
            });
            Value::Null
        }
        "get_hardware_info" => {
            let hw = hardware::detect();
            serde_json::to_value(hw).unwrap_or_else(|_| json!({}))
        }
        "recalibrate" => {
            let st = state.clone();
            std::thread::spawn(move || {
                let hw = hardware::detect();
                let profile = hardware::choose_profile(&hw);
                let (port, model, mode) = st
                    .cfg
                    .lock()
                    .map(|g| {
                        (
                            g.get("ollama_port").and_then(|v| v.as_u64()).unwrap_or(11434) as u16,
                            g.get("model")
                                .and_then(|v| v.as_str())
                                .unwrap_or("qwen3-vl:2b")
                                .to_string(),
                            g.get("hardware_mode")
                                .and_then(|v| v.as_str())
                                .unwrap_or("auto")
                                .to_string(),
                        )
                    })
                    .unwrap_or((11434, "qwen3-vl:2b".to_string(), "auto".to_string()));
                let url = format!("http://127.0.0.1:{}", port);
                let (tps, prof) = hardware::calibrate(&profile, &url, &model);
                let mut profile_data = prof.to_value();
                if mode == "eco" {
                    let ctx = profile_data["num_ctx"].as_u64().unwrap_or(4096).min(4096);
                    profile_data["num_ctx"] = json!(ctx);
                    profile_data["keep_alive"] = json!(if hw.on_battery { "2m" } else { "5m" });
                } else if mode == "max" {
                    let ctx = if hw.on_battery {
                        profile_data["num_ctx"].as_u64().unwrap_or(4096).min(4096)
                    } else {
                        32768
                    };
                    profile_data["num_ctx"] = json!(ctx);
                    profile_data["keep_alive"] = json!(if hw.on_battery { "2m" } else { "60m" });
                }
                if let Ok(mut g) = st.cfg.lock() {
                    g["num_ctx"] = profile_data["num_ctx"].clone();
                    g["keep_alive"] = profile_data["keep_alive"].clone();
                    g["profile"] = profile_data;
                    g["hw_speed"] = json!(tps);
                    let _ = config::save(&g);
                }
                st.toast(&format!("Готово: {} ток/с", tps));
            });
            Value::Null
        }
        "set_hotkey" => {
            let hk_enabled = state
                .cfg
                .lock()
                .map(|g| {
                    g.get("hotkeys_enabled")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false)
                })
                .unwrap_or(false);
            if !hk_enabled {
                return json!({"ok": false, "error": "Глобальные горячие клавиши отключены (hotkeys_enabled в config.json)."});
            }
            let mods: Vec<String> = args
                .first()
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(|s| s.to_string()))
                        .collect()
                })
                .unwrap_or_default();
            let key = args
                .get(1)
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_lowercase();
            if let Some(err) = validate_hotkey(&mods, &key) {
                return json!({"ok": false, "error": err});
            }
            let hk_val = json!({"modifiers": mods, "key": key});
            if let Ok(mut g) = state.cfg.lock() {
                g["hotkey"] = hk_val.clone();
                let _ = config::save(&g);
            }
            spawn_hotkey_thread(state.clone());
            if !state.hotkey_registered.load(Ordering::SeqCst) {
                let err = state
                    .hotkey_error
                    .lock()
                    .ok()
                    .and_then(|g| g.clone())
                    .unwrap_or_else(|| "Не удалось зарегистрировать горячую клавишу".to_string());
                return json!({"ok": false, "error": err});
            }
            json!({"ok": true, "hotkey": describe_hotkey(&hk_val)})
        }
        "remove_context" => {
            if let Some(cid) = args.first().and_then(|v| v.as_str()) {
                if let Ok(mut g) = state.context_chips.lock() {
                    g.remove(cid);
                }
            }
            Value::Null
        }
        "quick_command" => {
            let Some(idx) = args.first().and_then(|v| v.as_u64()) else {
                return json!({"ok": false, "error": "Быстрая команда не найдена."});
            };
            let cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
            let Some(cmd) = cfg
                .get("quick_commands")
                .and_then(|v| v.as_array())
                .and_then(|arr| arr.get(idx as usize))
                .cloned()
            else {
                return json!({"ok": false, "error": "Быстрая команда не найдена."});
            };
            let chips: Vec<(String, context::ContextInfo)> = state
                .context_chips
                .lock()
                .map(|g| g.iter().map(|(k, v)| (k.clone(), v.clone())).collect())
                .unwrap_or_default();
            run_quick_command(state, &cmd, &chips)
        }
        "save_response" => {
            let text = args.first().and_then(|v| v.as_str()).unwrap_or("");
            let target_dir = state.last_save_dir.lock().ok().and_then(|g| g.clone());
            let Some(dir_str) = target_dir else {
                return json!({"ok": false, "error": "Нечего сохранять."});
            };
            if text.trim().is_empty() {
                return json!({"ok": false, "error": "Нечего сохранять."});
            }
            let folder = PathBuf::from(&dir_str);
            if !folder.is_dir() {
                return json!({"ok": false, "error": format!("Папка недоступна: {}", folder.display())});
            }
            let mut candidate = folder.join("Аннотации.md");
            let mut idx = 2;
            while candidate.exists() {
                candidate = folder.join(format!("Аннотации ({}).md", idx));
                idx += 1;
            }
            match fs::write(&candidate, format!("{}\n", text.trim_end())) {
                Ok(_) => json!({
                    "ok": true,
                    "path": candidate.to_string_lossy(),
                    "name": candidate.file_name().unwrap_or_default().to_string_lossy()
                }),
                Err(e) => json!({"ok": false, "error": format!("Не удалось сохранить: {}", e)}),
            }
        }
        "paste_to_source_window" | "replace_selection" => {
            let text = args
                .first()
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let hwnd = state.source_hwnd.load(Ordering::SeqCst) as isize;
            std::thread::spawn(move || {
                paste_to_source_window(hwnd, &text);
            });
            Value::Null
        }
        "clear_history" => {
            let _ = fs::remove_file(config::history_db());
            state.toast("История очищена");
            Value::Null
        }
        "add_skill" => {
            let Some(path) = rfd::FileDialog::new()
                .add_filter("Скилы (*.py;*.md)", &["py", "md"])
                .pick_file()
            else {
                return json!({"status": "cancelled"});
            };
            let source = tools::resolve_path(&path.to_string_lossy());
            let ext = source
                .extension()
                .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
                .unwrap_or_default();
            if !matches!(ext.as_str(), ".py" | ".md") || !source.is_file() {
                return json!({"status": "error", "error": "Поддерживаются только файлы скилов .py или .md"});
            }
            let sha = match extensions::compute_sha256(&source) {
                Ok(s) => s,
                Err(e) => return json!({"status": "error", "error": e}),
            };
            let kind = if ext == ".md" {
                "prompt_skill"
            } else {
                "skill"
            };
            let stem = source
                .file_stem()
                .map(|s| s.to_string_lossy().to_string())
                .unwrap_or_default();
            let name = if ext != ".md" || !stem.eq_ignore_ascii_case("skill") {
                stem
            } else {
                source
                    .parent()
                    .and_then(|p| p.file_name())
                    .map(|n| n.to_string_lossy().to_string())
                    .unwrap_or(stem)
            };
            json!({
                "status": "confirm",
                "path": source.to_string_lossy(),
                "sha256": sha,
                "name": name,
                "kind": kind,
                "ext": ext
            })
        }
        "confirm_skill_import" => {
            let source_path = args.first().and_then(|v| v.as_str()).unwrap_or("");
            let sha256 = args.get(1).and_then(|v| v.as_str()).unwrap_or("");
            let approved = args.get(2).and_then(|v| v.as_bool()).unwrap_or(false);
            if !approved {
                return json!({"ok": false, "error": "Импорт отменён"});
            }
            let source = tools::resolve_path(source_path);
            let ext = source
                .extension()
                .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
                .unwrap_or_default();
            if !matches!(ext.as_str(), ".py" | ".md") || !source.is_file() {
                return json!({"ok": false, "error": "Файл скила не найден"});
            }
            if extensions::compute_sha256(&source).ok().as_deref() != Some(sha256) {
                return json!({"ok": false, "error": "Файл изменился после подтверждения. Выберите его заново."});
            }

            if ext == ".md" {
                let prompt_dir = config::prompt_skills_dir();
                let _ = fs::create_dir_all(&prompt_dir);
                if fs::metadata(&source).map(|m| m.len()).unwrap_or(0) > 2 * 1024 * 1024 {
                    return json!({"ok": false, "error": "Файл инструкции (.md) слишком большой (максимум 2 МБ)"});
                }
                let stem = source
                    .file_stem()
                    .map(|s| s.to_string_lossy().to_string())
                    .unwrap_or_default();
                let base_name = if !stem.eq_ignore_ascii_case("skill") {
                    stem
                } else {
                    source
                        .parent()
                        .and_then(|p| p.file_name())
                        .map(|n| n.to_string_lossy().to_string())
                        .unwrap_or(stem)
                };
                let base = extension_library::slug(&base_name);
                let mut target_dir = prompt_dir.join(&base);
                let mut suffix = 2;
                while target_dir.exists() {
                    target_dir = prompt_dir.join(format!("{}_{}", base, suffix));
                    suffix += 1;
                }
                let _ = fs::create_dir_all(&target_dir);
                let _ = fs::copy(&source, target_dir.join("SKILL.md"));
                let folder_name = target_dir
                    .file_name()
                    .unwrap_or_default()
                    .to_string_lossy()
                    .to_string();
                let record = json!({"name": base_name, "folder": folder_name, "enabled": true});
                if let Ok(mut g) = state.cfg.lock() {
                    let mut arr = g
                        .get("prompt_skills")
                        .and_then(|v| v.as_array())
                        .cloned()
                        .unwrap_or_default();
                    arr.retain(|x| x.get("folder").and_then(|f| f.as_str()) != Some(&folder_name));
                    arr.push(record);
                    g["prompt_skills"] = Value::Array(arr);
                    let _ = config::save(&g);
                }
                state.js("window.refreshSettings && window.refreshSettings()");
                return json!({"ok": true, "kind": "prompt_skill", "name": base_name, "folder": folder_name});
            }

            let skills_dir = config::skills_dir();
            let _ = fs::create_dir_all(&skills_dir);
            if fs::metadata(&source).map(|m| m.len()).unwrap_or(0) > 1024 * 1024 {
                return json!({"ok": false, "error": "Файл скила слишком большой (максимум 1 МБ)"});
            }
            let fname = source
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_string();
            let target = tools::resolve_path(&skills_dir.join(&fname).to_string_lossy());
            if target != source {
                let _ = fs::copy(&source, &target);
            }
            let stem = target
                .file_stem()
                .unwrap_or_default()
                .to_string_lossy()
                .to_string();
            let mut confirmed = HashMap::new();
            confirmed.insert(target.to_string_lossy().to_string(), sha256.to_string());
            let (ok, curr_hash, schemas) = extensions::load_skill(&target, &confirmed);
            if !ok {
                return json!({"ok": false, "error": format!("Скил не загрузился ({})", curr_hash)});
            }
            let record =
                json!({"name": stem, "file": fname, "sha256": sha256, "enabled": true});
            if let Ok(mut g) = state.cfg.lock() {
                let mut arr = g
                    .get("skills")
                    .and_then(|v| v.as_array())
                    .cloned()
                    .unwrap_or_default();
                arr.retain(|x| x.get("file").and_then(|f| f.as_str()) != Some(&fname));
                arr.push(record);
                g["skills"] = Value::Array(arr);
                let _ = config::save(&g);
            }
            state.js("window.refreshSettings && window.refreshSettings()");
            json!({"ok": true, "kind": "skill", "tools": schemas.len(), "name": stem})
        }
        "add_mcp_server" => {
            let raw_name = args.first().and_then(|v| v.as_str()).unwrap_or("").trim();
            let command = args
                .get(1)
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string();
            let args_json = args.get(2).and_then(|v| v.as_str()).unwrap_or("[]");
            let url = args
                .get(3)
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string();
            let parsed_args: Value = match serde_json::from_str::<Value>(args_json) {
                Ok(v) if v.is_array() => v,
                _ => {
                    state.toast("Аргументы должны быть JSON-массивом строк");
                    return Value::Null;
                }
            };
            let name: String = raw_name
                .chars()
                .map(|ch| {
                    if ch.is_alphanumeric() || ch == '-' || ch == '_' {
                        ch
                    } else {
                        '_'
                    }
                })
                .collect();
            if name.is_empty() || (url.is_empty() && command.is_empty()) {
                state.toast("Укажите имя и команду или HTTP URL MCP-сервера");
                return Value::Null;
            }
            let mut server = json!({
                "name": name,
                "command": command,
                "args": parsed_args,
                "enabled": true
            });
            if !url.is_empty() {
                server["url"] = json!(url);
            }
            state.toast(&format!("Подключение к MCP {}…", name));
            let st = state.clone();
            std::thread::spawn(move || {
                let res = extensions::connect_mcp_server(&server);
                if res.get("ok").and_then(|v| v.as_bool()) == Some(true) {
                    if let Ok(mut g) = st.cfg.lock() {
                        let mut arr = g
                            .get("mcp_servers")
                            .and_then(|v| v.as_array())
                            .cloned()
                            .unwrap_or_default();
                        arr.retain(|s| s.get("name").and_then(|n| n.as_str()) != Some(&name));
                        arr.push(server);
                        g["mcp_servers"] = Value::Array(arr);
                        let _ = config::save(&g);
                    }
                    let tcount = res.get("tools").and_then(|v| v.as_u64()).unwrap_or(0);
                    st.toast(&format!(
                        "MCP {}: подключено, инструментов {}",
                        name, tcount
                    ));
                    st.js("window.refreshSettings && window.refreshSettings()");
                } else {
                    let err = res
                        .get("error")
                        .and_then(|v| v.as_str())
                        .unwrap_or("ошибка");
                    st.toast(&format!("Не удалось подключить {}: {}", name, err));
                }
            });
            Value::Null
        }
        "set_extension_enabled" => {
            let kind = args.first().and_then(|v| v.as_str()).unwrap_or("");
            let name = args.get(1).and_then(|v| v.as_str()).unwrap_or("");
            let enabled = args.get(2).and_then(|v| v.as_bool()).unwrap_or(false);
            let mut cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();

            if kind == "prompt_skill" {
                let Some(arr) = cfg.get_mut("prompt_skills").and_then(|v| v.as_array_mut()) else {
                    return json!({"ok": false, "error": "Инструкция-скил не найдена"});
                };
                let Some(item) = arr.iter_mut().find(|x| {
                    x.get("name").and_then(|n| n.as_str()) == Some(name)
                        || x.get("folder").and_then(|f| f.as_str()) == Some(name)
                }) else {
                    return json!({"ok": false, "error": "Инструкция-скил не найдена"});
                };
                item["enabled"] = json!(enabled);
                let _ = config::save(&cfg);
                if let Ok(mut g) = state.cfg.lock() {
                    *g = cfg;
                }
                return json!({"ok": true, "enabled": enabled});
            }

            if kind == "skill" {
                let Some(arr) = cfg.get_mut("skills").and_then(|v| v.as_array_mut()) else {
                    return json!({"ok": false, "error": "Скил не найден"});
                };
                let Some(item) = arr.iter_mut().find(|x| {
                    x.get("name").and_then(|n| n.as_str()) == Some(name)
                        || x.get("file").and_then(|f| f.as_str()) == Some(name)
                }) else {
                    return json!({"ok": false, "error": "Скил не найден"});
                };
                let file = item
                    .get("file")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let sha = item
                    .get("sha256")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                if enabled {
                    let path =
                        tools::resolve_path(&config::skills_dir().join(&file).to_string_lossy());
                    let mut confirmed = HashMap::new();
                    confirmed.insert(path.to_string_lossy().to_string(), sha);
                    let (ok, _, _) = extensions::load_skill(&path, &confirmed);
                    if !ok {
                        return json!({"ok": false, "error": "Файл изменён или скил содержит ошибку; импортируйте его повторно"});
                    }
                } else {
                    extensions::unload_skill(&file);
                }
                item["enabled"] = json!(enabled);
                let _ = config::save(&cfg);
                if let Ok(mut g) = state.cfg.lock() {
                    *g = cfg;
                }
                return json!({"ok": true, "enabled": enabled});
            }

            if kind == "mcp" {
                let Some(arr) = cfg.get_mut("mcp_servers").and_then(|v| v.as_array_mut()) else {
                    return json!({"ok": false, "error": "MCP-сервер не найден"});
                };
                let Some(server) = arr
                    .iter_mut()
                    .find(|x| x.get("name").and_then(|n| n.as_str()) == Some(name))
                    .cloned()
                else {
                    return json!({"ok": false, "error": "MCP-сервер не найден"});
                };
                if !enabled {
                    extensions::disconnect_mcp_server(name);
                    if let Some(s) = arr
                        .iter_mut()
                        .find(|x| x.get("name").and_then(|n| n.as_str()) == Some(name))
                    {
                        s["enabled"] = json!(false);
                    }
                    let _ = config::save(&cfg);
                    if let Ok(mut g) = state.cfg.lock() {
                        *g = cfg;
                    }
                    return json!({"ok": true, "enabled": false});
                }
                let st = state.clone();
                let name_owned = name.to_string();
                std::thread::spawn(move || {
                    let res = extensions::connect_mcp_server(&server);
                    if res.get("ok").and_then(|v| v.as_bool()) == Some(true) {
                        if let Ok(mut g) = st.cfg.lock() {
                            if let Some(arr) =
                                g.get_mut("mcp_servers").and_then(|v| v.as_array_mut())
                            {
                                if let Some(s) = arr.iter_mut().find(|x| {
                                    x.get("name").and_then(|n| n.as_str()) == Some(&name_owned)
                                }) {
                                    s["enabled"] = json!(true);
                                }
                            }
                            let _ = config::save(&g);
                        }
                        st.toast(&format!("MCP {}: подключено", name_owned));
                    } else {
                        st.toast(&format!("Не удалось подключить {}", name_owned));
                    }
                    st.js("window.refreshSettings && window.refreshSettings()");
                });
                return json!({"ok": true, "pending": true});
            }

            json!({"ok": false, "error": "Неизвестный тип расширения"})
        }
        "remove_extension" => {
            let kind = args.first().and_then(|v| v.as_str()).unwrap_or("");
            let name = args.get(1).and_then(|v| v.as_str()).unwrap_or("");
            let mut cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();

            if kind == "skill" {
                let mut arr = cfg
                    .get("skills")
                    .and_then(|v| v.as_array())
                    .cloned()
                    .unwrap_or_default();
                let before = arr.len();
                arr.retain(|x| {
                    let matched = x.get("name").and_then(|n| n.as_str()) == Some(name)
                        || x.get("file").and_then(|f| f.as_str()) == Some(name);
                    if matched {
                        let f = x.get("file").and_then(|f| f.as_str()).unwrap_or(name);
                        extensions::unload_skill(f);
                    }
                    !matched
                });
                if arr.len() == before {
                    return json!({"ok": false, "error": "Скил не найден"});
                }
                cfg["skills"] = Value::Array(arr);
            } else if kind == "prompt_skill" {
                let mut arr = cfg
                    .get("prompt_skills")
                    .and_then(|v| v.as_array())
                    .cloned()
                    .unwrap_or_default();
                let before = arr.len();
                arr.retain(|x| {
                    let matched = x.get("name").and_then(|n| n.as_str()) == Some(name)
                        || x.get("folder").and_then(|f| f.as_str()) == Some(name);
                    if matched {
                        if let Some(f) = x.get("folder").and_then(|f| f.as_str()) {
                            let p = config::prompt_skills_dir().join(f);
                            let _ = fs::remove_dir_all(p);
                        }
                    }
                    !matched
                });
                if arr.len() == before {
                    return json!({"ok": false, "error": "Инструкция-скил не найдена"});
                }
                cfg["prompt_skills"] = Value::Array(arr);
            } else if kind == "mcp" {
                let mut arr = cfg
                    .get("mcp_servers")
                    .and_then(|v| v.as_array())
                    .cloned()
                    .unwrap_or_default();
                let before = arr.len();
                arr.retain(|x| x.get("name").and_then(|n| n.as_str()) != Some(name));
                if arr.len() == before {
                    return json!({"ok": false, "error": "MCP-сервер не найден"});
                }
                extensions::disconnect_mcp_server(name);
                cfg["mcp_servers"] = Value::Array(arr);
            } else {
                return json!({"ok": false, "error": "Неизвестный тип расширения"});
            }

            let _ = config::save(&cfg);
            if let Ok(mut g) = state.cfg.lock() {
                *g = cfg;
            }
            state.js("window.refreshSettings && window.refreshSettings()");
            json!({"ok": true})
        }
        _ => Value::Null,
    }
}

fn make_tray_icon() -> TrayIconImage {
    let icon_path = context_menu::icon_path();
    if let Ok(img) = image::open(&icon_path) {
        let rgba = img.resize_exact(32, 32, image::imageops::FilterType::Lanczos3).to_rgba8();
        if let Ok(ic) = TrayIconImage::from_rgba(rgba.into_raw(), 32, 32) {
            return ic;
        }
    }
    // Программная генерация синего круга
    let mut img = RgbaImage::new(32, 32);
    for y in 0..32i32 {
        for x in 0..32i32 {
            let dx = x - 16;
            let dy = y - 16;
            if dx * dx + dy * dy <= 14 * 14 {
                img.put_pixel(x as u32, y as u32, image::Rgba([0, 113, 227, 255]));
            }
        }
    }
    TrayIconImage::from_rgba(img.into_raw(), 32, 32).unwrap()
}

#[cfg(windows)]
fn attach_console_if_cli() {
    unsafe {
        use windows_sys::Win32::System::Console::{AttachConsole, ATTACH_PARENT_PROCESS};
        let _ = AttachConsole(ATTACH_PARENT_PROCESS);
    }
}

fn run_doctor() -> i32 {
    println!("======================================================");
    println!("       ContextAI (Rust) — Диагностика системы         ");
    println!("======================================================");
    println!("Каталог приложения: {}", config::app_dir().display());
    if let Ok(exe) = env::current_exe() {
        println!("Исполняемый файл:   {}", exe.display());
    }
    println!("[OK] Нативный бинарник Rust (зависимости Python не требуются)");

    // Проверка WebView2
    let mut wv2_ok = false;
    let hklm = RegKey::predef(HKEY_LOCAL_MACHINE);
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let wv2_keys = [
        (
            &hklm,
            r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-9447-4EC8-854B-4E390A703043}",
        ),
        (
            &hkcu,
            r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-9447-4EC8-854B-4E390A703043}",
        ),
    ];
    for (root, kpath) in wv2_keys {
        if let Ok(k) = root.open_subkey(kpath) {
            if let Ok(pv) = k.get_value::<String, _>("pv") {
                if !pv.is_empty() {
                    println!("[OK] WebView2 Runtime найден (версия {})", pv);
                    wv2_ok = true;
                    break;
                }
            }
        }
    }
    if !wv2_ok {
        println!("[WARN] WebView2 Runtime не найден в стандартных ветках реестра");
    }

    if let Some(ver) = ollama_manager::query_server_version(11434, 1500) {
        println!(
            "[OK] Сервер Ollama активен на 127.0.0.1:11434 (версия: {})",
            ver
        );
    } else {
        println!("[WARN] Сервер Ollama не отвечает на 127.0.0.1:11434 (будет запущен автоматически)");
    }

    println!();
    context_menu::print_status();
    println!("\n[ИТОГ] Окружение готово к запуску ContextAI.");
    0
}

fn cli_hardware() {
    let hw = hardware::detect();
    let profile = hardware::choose_profile(&hw);
    let out = json!({
        "hardware": {
            "gpu_name": hw.gpu.name,
            "vram_gb": ((hw.gpu.vram_total_mb as f64 / 1024.0) * 100.0).round() / 100.0,
            "ram_gb": ((hw.ram_total_mb as f64 / 1024.0) * 100.0).round() / 100.0,
            "cores": hw.physical_cores,
            "on_battery": hw.on_battery,
            "gpu_type": hw.gpu.gpu_type,
            "is_discrete": hw.gpu.is_discrete
        },
        "profile": profile.to_value()
    });
    println!(
        "{}",
        serde_json::to_string_pretty(&out).unwrap_or_default()
    );
}

fn cli_selftest() -> i32 {
    println!("Запуск встроенных самопроверок ContextAI (Rust)...");
    let hw = hardware::detect();
    let prof = hardware::choose_profile(&hw);
    assert!(prof.num_ctx >= 2048);
    assert!(ollama_manager::version_ok("0.12.7"));
    assert!(!ollama_manager::version_ok("0.11.0"));
    assert!(tools::check_path(r"C:\Windows\System32", None).is_err());
    assert!(requests::detect_sort("Разложи файлы по типам").is_some());
    assert!(requests::detect_sort("Организуй встречу").is_none());
    println!("[OK] Все встроенные проверки успешно пройдены!");
    0
}

/// Один запрос для автотеста (tests/scenario_test.py): то же, что делает окно,
/// но без окна и с автоматическим подтверждением. Поэтому режим работает только
/// внутри временной папки и не даёт модели выйти за её пределы.
fn cli_scenario(folder: &str, text: &str) -> i32 {
    let root = tools::resolve_path(folder);
    let temp = tools::resolve_path(&env::temp_dir().to_string_lossy());
    if env::var("CONTEXTAI_TEST").as_deref() != Ok("1")
        || !root.is_dir()
        || root == temp
        || !root.starts_with(&temp)
    {
        println!("{}", json!({"error": "Режим теста работает только внутри временной папки"}));
        return 2;
    }

    let mut cfg = config::load();
    if let Some(Value::Object(extra)) = env::var("CONTEXTAI_TEST_OVERRIDES")
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
    {
        for (key, value) in extra {
            cfg[key.as_str()] = value;
        }
    }
    let folder = root.to_string_lossy().to_string();
    cfg["tools_modify_enabled"] = json!(true);
    cfg["whitelist_roots"] = json!([]);
    cfg["active_context_paths"] = json!([folder]);
    cfg["backup_dir"] = json!(format!("{}-backups", folder));

    let chip = json!({"id": "test", "type": "files", "summary": "", "items": [folder]});
    let messages = build_messages(&|_| None, &cfg, text, &[chip]);
    let direct = messages.last().is_some_and(|m| m.get("contextai_action").is_some());

    let started = Instant::now();
    let answer = std::cell::RefCell::new(String::new());
    let mut calls: Vec<Value> = Vec::new();
    let mut error = Value::Null;
    let mut stats = Value::Null;
    let mut confirms = 0;
    agent::Agent::new(cfg.clone()).stream_chat(
        messages,
        |t| answer.borrow_mut().push_str(t),
        |_| {},
        |name, args, _| {
            let allowed = tools::MODIFY_TOOLS.contains(&name) && name != "delete_to_recycle_bin";
            let result = if tools::tool_needs_confirm(name) && allowed {
                tools::execute_tool(
                    name,
                    args,
                    &mut cfg.clone(),
                    Some(|_: &str| {
                        confirms += 1;
                        true
                    }),
                )
            } else if tools::tool_needs_confirm(name)
                || name.starts_with("skill_")
                || name.starts_with("mcp_")
            {
                json!({"ok": false, "data": "Недоступно в режиме теста."})
            } else {
                tools::execute_tool::<fn(&str) -> bool>(name, args, &mut cfg.clone(), None)
            };
            calls.push(json!({"tool": name, "args": args, "ok": result["ok"], "data": result["data"]}));
            result
        },
        |s| stats = s,
        |e| error = json!(e),
    );
    println!(
        "{}",
        json!({
            "direct": direct,
            "model": cfg["model"],
            "answer": answer.into_inner(),
            "calls": calls,
            "confirms": confirms,
            "stats": stats,
            "error": error,
            "seconds": started.elapsed().as_secs_f64(),
        })
    );
    i32::from(!error.is_null())
}

fn cli_no_ui(mut cfg: Value) {
    println!("ContextAI — консольный чат. Ctrl+C для выхода.");
    let base_prompt = cfg
        .get("system_prompt")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let sys_prompt = extension_library::append_prompt_skills(base_prompt, &cfg);
    let mut messages = vec![json!({"role": "system", "content": sys_prompt})];
    let mut ag = agent::Agent::new(cfg.clone());

    let stdin = io::stdin();
    loop {
        print!("Вы: ");
        let _ = io::stdout().flush();
        let mut line = String::new();
        if stdin.read_line(&mut line).unwrap_or(0) == 0 {
            break;
        }
        let input = line.trim();
        if input.is_empty() {
            continue;
        }
        messages.push(json!({"role": "user", "content": input}));

        ag.stream_chat(
            messages.clone(),
            |t| {
                print!("{}", t);
                let _ = io::stdout().flush();
            },
            |th| {
                print!("\x1b[90m[думаю: {}]\x1b[0m", th);
                let _ = io::stdout().flush();
            },
            |name, args, _| {
                if tools::tool_needs_confirm(name) {
                    tools::execute_tool(
                        name,
                        args,
                        &mut cfg,
                        Some(|msg: &str| {
                            print!("{}\nРазрешить? [y/N]: ", msg);
                            let _ = io::stdout().flush();
                            let mut ans = String::new();
                            let _ = io::stdin().read_line(&mut ans);
                            matches!(ans.trim().to_lowercase().as_str(), "y" | "yes" | "д" | "да")
                        }),
                    )
                } else {
                    tools::execute_tool::<fn(&str) -> bool>(name, args, &mut cfg, None)
                }
            },
            |s| {
                println!(
                    "\n[{} итер.]",
                    s.get("iterations").and_then(|v| v.as_u64()).unwrap_or(0)
                );
            },
            |e| {
                println!("\nОшибка: {}", e);
            },
        );
    }
}

fn mime_for_path(path: &Path) -> &'static str {
    match path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase()
        .as_str()
    {
        "html" | "htm" => "text/html; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "js" => "application/javascript; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "ico" => "image/x-icon",
        "png" => "image/png",
        "svg" => "image/svg+xml",
        _ => "application/octet-stream",
    }
}

fn get_screen_workarea() -> (i32, i32, i32, i32, f64) {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::Foundation::RECT;
        use windows_sys::Win32::UI::HiDpi::GetDpiForSystem;
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            GetSystemMetrics, SystemParametersInfoW, SM_CXSCREEN, SM_CYSCREEN, SPI_GETWORKAREA,
        };
        let scale = (GetDpiForSystem() as f64 / 96.0).max(1.0);
        let mut work: RECT = std::mem::zeroed();
        if SystemParametersInfoW(SPI_GETWORKAREA, 0, &mut work as *mut _ as *mut _, 0) == 0 {
            work.left = 0;
            work.top = 0;
            work.right = GetSystemMetrics(SM_CXSCREEN);
            work.bottom = GetSystemMetrics(SM_CYSCREEN);
        }
        return (
            (work.left as f64 / scale).round() as i32,
            (work.top as f64 / scale).round() as i32,
            (work.right as f64 / scale).round() as i32,
            (work.bottom as f64 / scale).round() as i32,
            scale,
        );
    }
    #[cfg(not(windows))]
    (0, 0, 1920, 1080, 1.0)
}

fn write_diag(msg: &str) {
    let p = config::log_dir().join("rust_startup.log");
    if let Some(parent) = p.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(mut f) = fs::OpenOptions::new().create(true).append(true).open(p) {
        let _ = writeln!(f, "{}", msg);
    }
}

fn main() {
    write_diag("1: main() started");
    context::init_dpi_awareness();
    let raw_args: Vec<String> = env::args().skip(1).collect();
    let parsed = parse_launch_args(&raw_args);
    write_diag(&format!("2: args parsed: {:?}", raw_args));

    let is_cli = parsed.doctor
        || parsed.selftest
        || parsed.setup_only
        || parsed.hardware
        || parsed.no_ui
        || parsed.menu_install
        || parsed.menu_uninstall
        || parsed.menu_status;

    if is_cli || parsed.debug {
        #[cfg(windows)]
        attach_console_if_cli();
    }

    if parsed.menu_install {
        let (ok, _) = context_menu::install(None);
        std::process::exit(if ok { 0 } else { 1 });
    }
    if parsed.menu_uninstall {
        let (ok, _) = context_menu::uninstall();
        std::process::exit(if ok { 0 } else { 1 });
    }
    if parsed.menu_status {
        std::process::exit(context_menu::print_status());
    }
    // Служебный режим установщика: только записать список команд для DLL.
    if parsed.write_win11_menu {
        std::process::exit(if win11_menu::write_menu(None).is_ok() { 0 } else { 1 });
    }
    if parsed.scenario {
        // --scenario <папка> <запрос>; запрос берём как есть, это не путь.
        let values: Vec<&String> = raw_args.iter().filter(|a| *a != "--scenario").collect();
        std::process::exit(match values.as_slice() {
            [folder, text] => cli_scenario(folder, text),
            _ => 2,
        });
    }
    if parsed.doctor {
        std::process::exit(run_doctor());
    }
    if parsed.hardware {
        cli_hardware();
        std::process::exit(0);
    }
    if parsed.selftest {
        std::process::exit(cli_selftest());
    }

    // Быстрый путь второго экземпляра
    if !is_cli && !claim_single_instance() {
        write_diag("3: claim_single_instance=false, exiting");
        if !parsed.tray {
            if let Ok(req) = post_launch_request(&json!({
                "paths": parsed.paths,
                "run": parsed.run
            })) {
                let _ = wait_for_launch_ack(&req, Duration::from_millis(2500));
            }
        }
        std::process::exit(0);
    }
    write_diag("3: claim_single_instance=true");

    let mut cfg = config::load();
    if cfg
        .get("whitelist_roots")
        .and_then(|v| v.as_array())
        .map_or(true, |a| a.is_empty())
    {
        cfg["whitelist_roots"] = Value::Array(
            config::get_whitelist_defaults()
                .into_iter()
                .map(Value::String)
                .collect(),
        );
        let _ = config::save(&cfg);
    }

    if parsed.setup_only {
        let ok = ollama_manager::run_setup(
            &mut cfg,
            |s| {
                for step in &s.steps {
                    println!("  [{}] {}", step.status, step.label);
                }
            },
            |_| {},
            |e| eprintln!("Ошибка: {}", e),
        );
        std::process::exit(if ok { 0 } else { 1 });
    }

    if parsed.no_ui {
        cli_no_ui(cfg);
        std::process::exit(0);
    }

    // Главное меню Windows 11: команды и путь к этой копии программы.
    if let Err(e) = win11_menu::write_menu(
        cfg.get("quick_commands")
            .and_then(|v| v.as_array())
            .map(|v| v.as_slice()),
    ) {
        write_diag(&format!("win11 menu.json: {}", e));
    }

    if cfg
        .get("autostart")
        .and_then(|v| v.as_bool())
        .unwrap_or(true)
    {
        let _ = set_autostart(true);
    }

    let port = cfg
        .get("ollama_port")
        .and_then(|v| v.as_u64())
        .unwrap_or(11434) as u16;
    write_diag("4: checking ollama");
    let ver = ollama_manager::query_server_version(port, 800);
    let has_server = ver
        .as_deref()
        .map(ollama_manager::version_ok)
        .unwrap_or(false);
    let model_name = cfg
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or("qwen3-vl:2b")
        .to_string();
    let has_model = if has_server {
        ollama_manager::model_exists(&model_name, port)
    } else {
        false
    };
    let needs_setup = !(has_server && has_model);
    write_diag(&format!("5: ollama checked, needs_setup={}", needs_setup));

    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let proxy = event_loop.create_proxy();

    let (wa_left, wa_top, wa_right, wa_bottom, _) = get_screen_workarea();
    let init_x = (wa_left + wa_right) / 2 - (IDLE_WINDOW_WIDTH as i32) / 2;
    let init_y = wa_top + (wa_bottom - wa_top) / 4 - (IDLE_WINDOW_HEIGHT as i32) / 2;

    let state = Arc::new(AppState {
        cfg: Mutex::new(cfg.clone()),
        proxy: proxy.clone(),
        pinned: AtomicBool::new(false),
        needs_setup: AtomicBool::new(needs_setup),
        ui_ready: AtomicBool::new(false),
        hotkey_registered: AtomicBool::new(false),
        hotkey_error: Mutex::new(None),
        startup_notice: Mutex::new(None),
        pending_paths: Mutex::new(parsed.paths.clone()),
        pending_run: Mutex::new(parsed.run.clone()),
        context_chips: Mutex::new(HashMap::new()),
        source_hwnd: AtomicU64::new(0),
        last_save_dir: Mutex::new(None),
        current_stop_flag: Mutex::new(None),
        confirm_seq: AtomicU64::new(0),
        pending_confirm: Mutex::new(None),
        window_pos: Mutex::new((init_x, init_y)),
        window_size: Mutex::new((IDLE_WINDOW_WIDTH as u32, IDLE_WINDOW_HEIGHT as u32)),
        hotkey_thread_id: AtomicU64::new(0),
        last_warmup_ms: AtomicU64::new(0),
    });

    // Горячие клавиши
    let hotkeys_enabled = cfg
        .get("hotkeys_enabled")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    if hotkeys_enabled {
        spawn_hotkey_thread(state.clone());
        if !state.hotkey_registered.load(Ordering::SeqCst) {
            let err = state.hotkey_error.lock().ok().and_then(|g| g.clone());
            if parsed.tray {
                if let Ok(mut g) = state.startup_notice.lock() {
                    *g = err;
                }
            } else {
                let st_hk = state.clone();
                std::thread::spawn(move || {
                    std::thread::sleep(Duration::from_millis(600));
                    let _ = st_hk.proxy.send_event(UserEvent::ShowWindow);
                    let msg = format!(
                        "{} Окно открыто; используйте иконку ContextAI в системном трее.",
                        err.unwrap_or_else(|| "Не удалось зарегистрировать горячую клавишу.".to_string())
                    );
                    st_hk.toast(&msg);
                });
            }
        }
    }

    // Системный трей
    let tray_menu = Menu::new();
    let item_title = MenuItem::new("ContextAI", false, None);
    let item_show = MenuItem::new("Показать окно ContextAI", true, None);
    let item_settings = MenuItem::new("Настройки", true, None);
    let item_quit = MenuItem::new("Выход", true, None);
    let show_id = item_show.id().clone();
    let settings_id = item_settings.id().clone();
    let quit_id = item_quit.id().clone();

    let _ = tray_menu.append(&item_title);
    let _ = tray_menu.append(&PredefinedMenuItem::separator());
    let _ = tray_menu.append(&item_show);
    let _ = tray_menu.append(&item_settings);
    let _ = tray_menu.append(&PredefinedMenuItem::separator());
    let _ = tray_menu.append(&item_quit);

    let _tray_icon = TrayIconBuilder::new()
        .with_tooltip("ContextAI")
        .with_icon(make_tray_icon())
        .with_menu(Box::new(tray_menu))
        .build()
        .ok();

    let proxy_tray = proxy.clone();
    std::thread::spawn(move || {
        let receiver = MenuEvent::receiver();
        while let Ok(ev) = receiver.recv() {
            if ev.id == show_id {
                let _ = proxy_tray.send_event(UserEvent::ShowWindow);
            } else if ev.id == settings_id {
                let _ = proxy_tray.send_event(UserEvent::OpenSettings);
            } else if ev.id == quit_id {
                let _ = proxy_tray.send_event(UserEvent::Quit);
            }
        }
    });

    // Наблюдатель очереди IPC от вторых экземпляров
    let proxy_ipc = proxy.clone();
    std::thread::spawn(move || {
        #[cfg(windows)]
        let event_handle = unsafe {
            use windows_sys::Win32::System::Threading::CreateEventW;
            let ev_w = to_wide_null(SHOW_EVENT_NAME);
            CreateEventW(std::ptr::null(), 0, 0, ev_w.as_ptr()) as usize
        };
        loop {
            #[cfg(windows)]
            unsafe {
                use windows_sys::Win32::System::Threading::WaitForSingleObject;
                if event_handle != 0 {
                    WaitForSingleObject(event_handle as _, 1000);
                } else {
                    std::thread::sleep(Duration::from_millis(300));
                }
            }
            let mut reqs = drain_launch_requests();
            if reqs.is_empty() {
                continue;
            }
            let _ = proxy_ipc.send_event(UserEvent::ShowWindow);
            std::thread::sleep(Duration::from_millis(150));
            reqs.extend(drain_launch_requests());
            let (paths, run) = merge_launch_requests(&reqs);
            let _ = proxy_ipc.send_event(UserEvent::LaunchRequest(paths, run));
        }
    });

    // Загрузка скилов и MCP в фоне
    let cfg_ext = cfg.clone();
    std::thread::spawn(move || {
        extensions::load_configured_extensions(&cfg_ext, &config::skills_dir());
    });

    // Создание окна и WebView2
    write_diag("6: building window");
    let window = WindowBuilder::new()
        .with_title("ContextAI")
        .with_inner_size(LogicalSize::new(IDLE_WINDOW_WIDTH, IDLE_WINDOW_HEIGHT))
        .with_min_inner_size(LogicalSize::new(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT))
        .with_position(LogicalPosition::new(init_x as f64, init_y as f64))
        .with_decorations(false)
        .with_resizable(true)
        .with_always_on_top(true)
        .with_visible(!parsed.tray)
        .build(&event_loop)
        .expect("Не удалось создать окно ContextAI");
    write_diag("7: window built, building webview");

    let ui_dir = config::static_dir().join("ui");
    let state_ipc = state.clone();
    let mut webview_ctx = wry::WebContext::new(Some(config::user_local_dir().join("webview2")));

    let webview = WebViewBuilder::with_web_context(&mut webview_ctx)
        .with_background_color((32, 33, 36, 255))
        .with_initialization_script(PYWEBVIEW_SHIM)
        .with_custom_protocol("contextai".to_string(), move |_id, request| {
            let uri_path = request.uri().path().trim_start_matches('/');
            write_diag(&format!("PROTO REQ: uri={} path={}", request.uri(), uri_path));
            let rel = if uri_path.is_empty() {
                "index.html"
            } else {
                uri_path
            };
            let full = tools::resolve_path(&ui_dir.join(rel).to_string_lossy());
            let ui_root = tools::resolve_path(&ui_dir.to_string_lossy());
            write_diag(&format!("PROTO FILE: full={} root={} is_file={}", full.display(), ui_root.display(), full.is_file()));
            if full.starts_with(&ui_root) && full.is_file() {
                if let Ok(mut bytes) = fs::read(&full) {
                    if rel == "index.html" {
                        if let Ok(html) = String::from_utf8(bytes.clone()) {
                            let patched = html.replace(
                                "http://127.0.0.1:* http://localhost:*",
                                "http://127.0.0.1:* http://localhost:* http://contextai.localhost https://contextai.localhost contextai:",
                            );
                            bytes = patched.into_bytes();
                        }
                    }
                    return Response::builder()
                        .header("Content-Type", mime_for_path(&full))
                        .header("Access-Control-Allow-Origin", "*")
                        .body(bytes.into())
                        .unwrap();
                }
            }
            Response::builder()
                .status(404)
                .body(Vec::new().into())
                .unwrap()
        })
        .with_ipc_handler(move |req| {
            let body = req.body().to_string();
            write_diag(&format!("IPC REQ: {}", body));
            let st = state_ipc.clone();
            std::thread::spawn(move || {
                let Ok(msg) = serde_json::from_str::<Value>(&body) else {
                    return;
                };
                let id = msg.get("id").and_then(|v| v.as_u64()).unwrap_or(0);
                let method = msg.get("method").and_then(|v| v.as_str()).unwrap_or("");
                let args = msg
                    .get("args")
                    .and_then(|v| v.as_array())
                    .cloned()
                    .unwrap_or_default();
                let res = handle_ipc_call(&st, method, &args);
                let res_json = serde_json::to_string(&res).unwrap_or_else(|_| "null".to_string());
                st.js(format!(
                    "window.__contextai_resolve && window.__contextai_resolve({}, {}, null)",
                    id, res_json
                ));
            });
        })
        .with_url("http://contextai.localhost/index.html")
        .build(&window)
        .expect("Не удалось инициализировать WebView2");
    write_diag("8: webview built, entering event_loop");

    if needs_setup {
        let st_setup = state.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(500));
            let _ = st_setup.proxy.send_event(UserEvent::ShowWindow);
            trigger_setup(st_setup);
        });
    } else if !parsed.paths.is_empty() || parsed.run.is_some() {
        let st_init = state.clone();
        std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(10);
            while !st_init.ui_ready.load(Ordering::SeqCst) && Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(50));
            }
            let paths = st_init
                .pending_paths
                .lock()
                .map(|mut g| std::mem::take(&mut *g))
                .unwrap_or_default();
            let run = st_init
                .pending_run
                .lock()
                .map(|mut g| g.take())
                .unwrap_or(None);
            let _ = st_init
                .proxy
                .send_event(UserEvent::LaunchRequest(paths, run));
        });
    } else if !parsed.tray {
        let st_show = state.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(250));
            let _ = st_show.proxy.send_event(UserEvent::ShowWindow);
        });
    }

    event_loop.run(move |event, _, control_flow| {
        *control_flow = ControlFlow::Wait;

        match event {
            Event::NewEvents(StartCause::Init) => {}
            Event::WindowEvent {
                event: WindowEvent::CloseRequested,
                ..
            } => {
                extensions::shutdown_extensions();
                ollama_manager::stop_server();
                *control_flow = ControlFlow::Exit;
            }
            Event::UserEvent(ue) => match ue {
                UserEvent::EvalJs(code) => {
                    let _ = webview.evaluate_script(&code);
                }
                UserEvent::ShowWindow => {
                    window.set_visible(true);
                    window.set_minimized(false);
                    window.set_always_on_top(true);
                    window.set_focus();
                    let _ = webview
                        .evaluate_script("document.getElementById('prompt-input')?.focus()");
                    state.warmup_model();
                }
                UserEvent::HideWindow => {
                    window.set_visible(false);
                }
                UserEvent::StartDrag => {
                    let _ = window.drag_window();
                }
                UserEvent::StartResize => {
                    let _ = window.drag_resize_window(tao::window::ResizeDirection::SouthEast);
                }
                UserEvent::MoveWindow(x, y) => {
                    if let Ok(mut g) = state.window_pos.lock() {
                        *g = (x, y);
                    }
                    window.set_outer_position(LogicalPosition::new(x as f64, y as f64));
                }
                UserEvent::ResizeWindow(req_w, req_h) => {
                    let (_, wa_top, wa_right, wa_bottom, _) = get_screen_workarea();
                    let max_w = (wa_right as u32).max(MIN_WINDOW_WIDTH as u32);
                    let max_h = ((wa_bottom - wa_top) as u32).max(MIN_WINDOW_HEIGHT as u32);
                    let scale = window.scale_factor();
                    let curr_logical = window.inner_size().to_logical::<u32>(scale);
                    let w = if req_w == 0 { curr_logical.width } else { req_w }
                        .clamp(MIN_WINDOW_WIDTH as u32, max_w);
                    let h = if req_h == 0 { curr_logical.height } else { req_h }
                        .clamp(MIN_WINDOW_HEIGHT as u32, max_h);
                    if let Ok(mut g) = state.window_size.lock() {
                        *g = (w, h);
                    }
                    window.set_inner_size(LogicalSize::new(w as f64, h as f64));

                    if let Ok(pos) = window.outer_position() {
                        let log_pos = pos.to_logical::<i32>(scale);
                        if log_pos.y + (h as i32) > wa_bottom {
                            let new_y = wa_top.max(wa_bottom - (h as i32));
                            if new_y != log_pos.y {
                                if let Ok(mut g) = state.window_pos.lock() {
                                    *g = (log_pos.x, new_y);
                                }
                                window.set_outer_position(LogicalPosition::new(log_pos.x as f64, new_y as f64));
                            }
                        }
                    }
                }
                UserEvent::OpenSettings => {
                    window.set_visible(true);
                    window.set_focus();
                    let _ = webview.evaluate_script("openSettings && openSettings()");
                }
                UserEvent::HotkeyMain => {
                    state.warmup_model();
                    let cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
                    let with_ss = cfg
                        .get("see_window_default")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    let mut ctx_info = context::capture(&cfg, with_ss);
                    state
                        .source_hwnd
                        .store(ctx_info.hwnd as u64, Ordering::SeqCst);
                    let chip_id = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .map(|d| d.as_nanos().to_string())
                        .unwrap_or_else(|_| "1".to_string());
                    ctx_info.id = chip_id.clone();
                    let ctx_dict = json!({
                        "id": chip_id,
                        "type": ctx_info.ctx_type,
                        "summary": ctx_info.summary,
                        "items": ctx_info.items,
                        "truncated": ctx_info.truncated
                    });
                    if let Ok(mut g) = state.context_chips.lock() {
                        g.insert(chip_id, ctx_info);
                    }
                    window.set_visible(true);
                    window.set_focus();
                    let _ = webview.evaluate_script(&format!(
                        "window.onContext && window.onContext({})",
                        ctx_dict
                    ));
                }
                UserEvent::HotkeyScreenshot => {
                    let cfg = state.cfg.lock().map(|g| g.clone()).unwrap_or_default();
                    let mut ctx_info = context::capture(&cfg, true);
                    state
                        .source_hwnd
                        .store(ctx_info.hwnd as u64, Ordering::SeqCst);
                    let chip_id = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .map(|d| d.as_nanos().to_string())
                        .unwrap_or_else(|_| "1".to_string());
                    ctx_info.id = chip_id.clone();
                    let ctx_dict = json!({
                        "id": chip_id,
                        "type": ctx_info.ctx_type,
                        "summary": ctx_info.summary
                    });
                    if let Ok(mut g) = state.context_chips.lock() {
                        g.insert(chip_id, ctx_info);
                    }
                    window.set_visible(true);
                    window.set_focus();
                    let _ = webview.evaluate_script(&format!(
                        "window.onContext && window.onContext({})",
                        ctx_dict
                    ));
                }
                UserEvent::LaunchRequest(paths, run) => {
                    handle_launch_request(&state, paths, run);
                }
                UserEvent::Quit => {
                    extensions::shutdown_extensions();
                    ollama_manager::stop_server();
                    *control_flow = ControlFlow::Exit;
                }
            },
            _ => {}
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_launch_paths_normalization() {
        assert_eq!(normalize_launch_path(r#"I:""#), r"I:\");
        assert_eq!(normalize_launch_path("C:"), r"C:\");
        assert_eq!(
            normalize_launch_path(r#"H:\Work\Folder""#),
            r"H:\Work\Folder"
        );
    }

    #[test]
    fn test_hardware_profiles() {
        let mut hw = hardware::HardwareInfo {
            ram_total_mb: 16384,
            ram_free_mb: 8192,
            physical_cores: 8,
            logical_cores: 16,
            gpu: hardware::GPUInfo {
                name: "RTX 3060".to_string(),
                vram_total_mb: 12288,
                vram_free_mb: 10000,
                driver_version: "550".to_string(),
                gpu_type: "nvidia".to_string(),
                is_discrete: true,
            },
            on_battery: false,
        };
        let p = hardware::choose_profile(&hw);
        assert_eq!(p.num_ctx, 32768);
        assert_eq!(p.num_gpu, -1);
        assert_eq!(p.keep_alive, "30m");

        hw.on_battery = true;
        let p_bat = hardware::choose_profile(&hw);
        assert_eq!(p_bat.num_ctx, 4096);
        assert_eq!(p_bat.keep_alive, "2m");
    }

    #[test]
    fn test_anti_loop_and_tagged_calls() {
        assert!(!agent::check_ngram_loop("Нормальный короткий ответ модели.", 6, 4));
        let repeated = "один два три четыре пять шесть ".repeat(6);
        assert!(agent::check_ngram_loop(&repeated, 6, 4));

        let mut buf = agent::TaggedToolCallBuffer::default();
        let vis1 = buf.push("Привет! <tool_ca");
        let vis2 = buf.push(r#"ll>{"name": "list_dir", "arguments": {"path": "."}}</tool_call> Готово"#);
        let (vis3, calls, invalid) = buf.finish();
        assert_eq!(format!("{}{}{}", vis1, vis2, vis3), "Привет!  Готово");
        assert!(!invalid);
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0]["function"]["name"], "list_dir");
    }

    #[test]
    fn test_path_security() {
        assert!(tools::check_path(r"\\server\share\file.txt", None).is_err());
        assert!(tools::check_path(r"C:\Windows\System32\cmd.exe", None).is_err());
        assert!(tools::check_path(r"C:\Program Files\App\test.exe", None).is_err());
    }
}
