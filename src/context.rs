use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use image::{DynamicImage, ImageFormat, RgbaImage};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs::{self, File};
use std::io::{Cursor, Read};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};
use sysinfo::{Pid, System};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextInfo {
    #[serde(default)]
    pub id: String,
    #[serde(rename = "type", default = "default_none")]
    pub ctx_type: String,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub items: Vec<Value>,
    #[serde(default)]
    pub truncated: bool,
    #[serde(default)]
    pub screenshot_b64: Option<String>,
    #[serde(default)]
    pub window_title: String,
    #[serde(default)]
    pub process_name: String,
    #[serde(default)]
    pub hwnd: isize,
}

fn default_none() -> String {
    "none".to_string()
}

impl Default for ContextInfo {
    fn default() -> Self {
        Self {
            id: String::new(),
            ctx_type: "none".to_string(),
            summary: String::new(),
            items: Vec::new(),
            truncated: false,
            screenshot_b64: None,
            window_title: String::new(),
            process_name: String::new(),
            hwnd: 0,
        }
    }
}

pub const MAX_FILES: usize = 50;
pub const MAX_TEXT_CHARS: usize = 8000;
pub const ANNOTATION_MAX_FILES: usize = 40;
pub const ANNOTATION_TOTAL_CHARS: usize = 24_000;
pub const ANNOTATION_MAX_EXCERPT: usize = 1_500;
pub const FOLDER_TREE_DEPTH: usize = 2;
pub const FOLDER_EXCERPT_MAX_FILES: usize = 40;
pub const FOLDER_EXCERPT_MAX_CHARS: usize = 1_200;
pub const DEFAULT_CONTEXT_BUDGET: usize = 12_000;
const MAX_SOURCE_BYTES: u64 = 50 * 1024 * 1024;

pub fn init_dpi_awareness() -> bool {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::UI::HiDpi::{
            SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
        };
        use windows_sys::Win32::UI::WindowsAndMessaging::SetProcessDPIAware;
        if SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) != 0 {
            return true;
        }
        return SetProcessDPIAware() != 0;
    }
    #[cfg(not(windows))]
    false
}

fn is_terminal_proc(name: &str) -> bool {
    matches!(
        name,
        "cmd.exe" | "powershell.exe" | "pwsh.exe" | "windowsterminal.exe" | "conhost.exe"
    )
}

fn is_creative_proc(name: &str) -> bool {
    matches!(
        name,
        "photoshop.exe" | "afterfx.exe" | "premiere.exe" | "illustrator.exe" | "indesign.exe"
    )
}

pub fn get_foreground_window_info() -> (isize, u32, String, String) {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            GetForegroundWindow, GetWindowTextW, GetWindowThreadProcessId,
        };
        let hwnd = GetForegroundWindow();
        if hwnd.is_null() {
            return (0, 0, String::new(), String::new());
        }
        let mut pid: u32 = 0;
        GetWindowThreadProcessId(hwnd, &mut pid);

        let mut buf = [0u16; 512];
        let len = GetWindowTextW(hwnd, buf.as_mut_ptr(), 512);
        let title = if len > 0 {
            String::from_utf16_lossy(&buf[..len as usize])
        } else {
            String::new()
        };

        let mut sys = System::new();
        sys.refresh_processes(sysinfo::ProcessesToUpdate::Some(&[Pid::from_u32(pid)]), true);
        let proc_name = sys
            .process(Pid::from_u32(pid))
            .map(|p| p.name().to_string_lossy().to_lowercase())
            .unwrap_or_default();

        return (hwnd as isize, pid, proc_name, title);
    }
    #[cfg(not(windows))]
    (0, 0, String::new(), String::new())
}

fn wait_modifiers_released() {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
            GetAsyncKeyState, VK_CONTROL, VK_MENU, VK_SHIFT,
        };
        let deadline = Instant::now() + Duration::from_millis(300);
        while Instant::now() < deadline {
            let held = [VK_CONTROL, VK_MENU, VK_SHIFT]
                .iter()
                .any(|&k| (GetAsyncKeyState(k as i32) as u16 & 0x8000) != 0);
            if !held {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}

pub fn get_clipboard_text() -> Option<String> {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::DataExchange::{
            CloseClipboard, GetClipboardData, IsClipboardFormatAvailable, OpenClipboard,
        };
        use windows_sys::Win32::System::Memory::{GlobalLock, GlobalUnlock};
        const CF_UNICODETEXT: u32 = 13;

        if OpenClipboard(std::ptr::null_mut()) == 0 {
            return None;
        }
        let mut res = None;
        if IsClipboardFormatAvailable(CF_UNICODETEXT) != 0 {
            let hmem = GetClipboardData(CF_UNICODETEXT);
            if !hmem.is_null() {
                let ptr = GlobalLock(hmem) as *const u16;
                if !ptr.is_null() {
                    let mut len = 0;
                    while *ptr.add(len) != 0 {
                        len += 1;
                    }
                    let slice = std::slice::from_raw_parts(ptr, len);
                    res = Some(String::from_utf16_lossy(slice));
                    let _ = GlobalUnlock(hmem);
                }
            }
        }
        let _ = CloseClipboard();
        return res;
    }
    #[cfg(not(windows))]
    None
}

pub fn set_clipboard_text(text: &str) {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::DataExchange::{
            CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData,
        };
        use windows_sys::Win32::System::Memory::{
            GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE,
        };
        const CF_UNICODETEXT: u32 = 13;

        if OpenClipboard(std::ptr::null_mut()) == 0 {
            return;
        }
        let _ = EmptyClipboard();
        let wide: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
        let bytes = wide.len() * 2;
        let hmem = GlobalAlloc(GMEM_MOVEABLE, bytes);
        if !hmem.is_null() {
            let dst = GlobalLock(hmem) as *mut u16;
            if !dst.is_null() {
                std::ptr::copy_nonoverlapping(wide.as_ptr(), dst, wide.len());
                let _ = GlobalUnlock(hmem);
                let _ = SetClipboardData(CF_UNICODETEXT, hmem);
            }
        }
        let _ = CloseClipboard();
    }
}

fn empty_clipboard() {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::DataExchange::{
            CloseClipboard, EmptyClipboard, OpenClipboard,
        };
        if OpenClipboard(std::ptr::null_mut()) != 0 {
            let _ = EmptyClipboard();
            let _ = CloseClipboard();
        }
    }
}

fn get_clipboard_seq() -> u32 {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::DataExchange::GetClipboardSequenceNumber;
        return GetClipboardSequenceNumber();
    }
    #[cfg(not(windows))]
    0
}

fn get_files_from_clipboard() -> Vec<String> {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::DataExchange::{
            CloseClipboard, GetClipboardData, IsClipboardFormatAvailable, OpenClipboard,
        };
        use windows_sys::Win32::UI::Shell::DragQueryFileW;
        const CF_HDROP: u32 = 15;

        let mut files = Vec::new();
        if OpenClipboard(std::ptr::null_mut()) == 0 {
            return files;
        }
        if IsClipboardFormatAvailable(CF_HDROP) != 0 {
            let hdrop = GetClipboardData(CF_HDROP);
            if !hdrop.is_null() {
                let count = DragQueryFileW(hdrop as _, 0xFFFFFFFF, std::ptr::null_mut(), 0);
                for i in 0..count.min(MAX_FILES as u32) {
                    let len = DragQueryFileW(hdrop as _, i, std::ptr::null_mut(), 0);
                    if len > 0 {
                        let mut buf = vec![0u16; (len + 1) as usize];
                        DragQueryFileW(hdrop as _, i, buf.as_mut_ptr(), len + 1);
                        if let Some(pos) = buf.iter().position(|&c| c == 0) {
                            buf.truncate(pos);
                        }
                        files.push(String::from_utf16_lossy(&buf));
                    }
                }
            }
        }
        let _ = CloseClipboard();
        return files;
    }
    #[cfg(not(windows))]
    Vec::new()
}

fn copy_keystroke_and_read_text(use_insert: bool) -> Option<String> {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
            keybd_event, KEYEVENTF_KEYUP, VK_CONTROL, VK_INSERT,
        };
        const VK_C: u8 = 0x43;
        let key = if use_insert { VK_INSERT as u8 } else { VK_C };

        empty_clipboard();
        let seq_empty = get_clipboard_seq();

        keybd_event(VK_CONTROL as u8, 0, 0, 0);
        keybd_event(key, 0, 0, 0);
        keybd_event(key, 0, KEYEVENTF_KEYUP, 0);
        keybd_event(VK_CONTROL as u8, 0, KEYEVENTF_KEYUP, 0);

        for _ in 0..15 {
            std::thread::sleep(Duration::from_millis(10));
            if get_clipboard_seq() != seq_empty {
                break;
            }
        }
        if get_clipboard_seq() == seq_empty {
            return None;
        }
        return get_clipboard_text().filter(|s| !s.is_empty());
    }
    #[cfg(not(windows))]
    None
}

pub fn take_window_screenshot(hwnd: isize, max_side: u32) -> Option<String> {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::Foundation::RECT;
        use windows_sys::Win32::Graphics::Gdi::{
            BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC,
            GetDIBits, ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB,
            DIB_RGB_COLORS, SRCCOPY,
        };
        use windows_sys::Win32::UI::WindowsAndMessaging::GetWindowRect;

        init_dpi_awareness();
        let mut rect: RECT = std::mem::zeroed();
        if GetWindowRect(hwnd as _, &mut rect) == 0 {
            return None;
        }
        let w = rect.right - rect.left;
        let h = rect.bottom - rect.top;
        if w <= 0 || h <= 0 {
            return None;
        }

        let hdc_screen = GetDC(std::ptr::null_mut());
        if hdc_screen.is_null() {
            return None;
        }
        let hdc_mem = CreateCompatibleDC(hdc_screen);
        let hbm = CreateCompatibleBitmap(hdc_screen, w, h);
        let old = SelectObject(hdc_mem, hbm);

        let _ = BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, rect.left, rect.top, SRCCOPY);

        let mut bmi: BITMAPINFO = std::mem::zeroed();
        bmi.bmiHeader.biSize = std::mem::size_of::<BITMAPINFOHEADER>() as u32;
        bmi.bmiHeader.biWidth = w;
        bmi.bmiHeader.biHeight = -h; // top-down
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;

        let mut pixels = vec![0u8; (w * h * 4) as usize];
        let copied = GetDIBits(
            hdc_mem,
            hbm,
            0,
            h as u32,
            pixels.as_mut_ptr() as *mut _,
            &mut bmi,
            DIB_RGB_COLORS,
        );

        SelectObject(hdc_mem, old);
        DeleteObject(hbm);
        DeleteDC(hdc_mem);
        ReleaseDC(std::ptr::null_mut(), hdc_screen);

        if copied == 0 {
            return None;
        }

        // BGRA -> RGBA
        for chunk in pixels.chunks_exact_mut(4) {
            chunk.swap(0, 2);
            chunk[3] = 255;
        }

        let img = RgbaImage::from_raw(w as u32, h as u32, pixels)?;
        let mut dyn_img = DynamicImage::ImageRgba8(img);
        let max_dim = (w as u32).max(h as u32);
        if max_dim > max_side && max_side > 0 {
            dyn_img = dyn_img.thumbnail(max_side, max_side);
        }

        let mut buf = Cursor::new(Vec::new());
        dyn_img.write_to(&mut buf, ImageFormat::Png).ok()?;
        return Some(BASE64.encode(buf.into_inner()));
    }
    #[cfg(not(windows))]
    None
}

pub fn capture(cfg: &Value, with_screenshot: bool) -> ContextInfo {
    let image_max_side = cfg
        .get("image_max_side")
        .and_then(|v| v.as_u64())
        .unwrap_or(1280) as u32;

    let (hwnd, _pid, proc_name, title) = get_foreground_window_info();
    let mut ctx = ContextInfo {
        hwnd,
        window_title: title.clone(),
        process_name: proc_name.clone(),
        ..Default::default()
    };

    wait_modifiers_released();

    if with_screenshot {
        ctx.screenshot_b64 = take_window_screenshot(hwnd, image_max_side);
        ctx.ctx_type = "screenshot".to_string();
        let label = if !title.is_empty() { &title } else { &proc_name };
        ctx.summary = format!("{} · скриншот", label);
        return ctx;
    }

    if is_creative_proc(&proc_name) {
        ctx.ctx_type = "window".to_string();
        ctx.summary = format!("{} ({})", title, proc_name);
        ctx.items = vec![json!({"type": "window_info", "title": title, "process": proc_name})];
        return ctx;
    }

    if proc_name.contains("explorer.exe") {
        let saved = get_clipboard_text();
        #[cfg(windows)]
        unsafe {
            use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
                keybd_event, KEYEVENTF_KEYUP, VK_CONTROL,
            };
            keybd_event(VK_CONTROL as u8, 0, 0, 0);
            keybd_event(0x43, 0, 0, 0);
            keybd_event(0x43, 0, KEYEVENTF_KEYUP, 0);
            keybd_event(VK_CONTROL as u8, 0, KEYEVENTF_KEYUP, 0);
            std::thread::sleep(Duration::from_millis(100));
        }
        let files = get_files_from_clipboard();
        if let Some(old) = saved {
            set_clipboard_text(&old);
        }
        if !files.is_empty() {
            let count = files.len();
            ctx.ctx_type = "files".to_string();
            ctx.truncated = count >= MAX_FILES;
            ctx.items = files.into_iter().map(Value::String).collect();
            let word = if count == 1 {
                "файл"
            } else if count < 5 {
                "файла"
            } else {
                "файлов"
            };
            ctx.summary = format!("{} {}", count, word);
            return ctx;
        }
        ctx.ctx_type = "window".to_string();
        ctx.summary = if !title.is_empty() {
            title
        } else {
            "Проводник".to_string()
        };
        return ctx;
    }

    let is_term = is_terminal_proc(&proc_name);
    let saved = get_clipboard_text();
    let copied = copy_keystroke_and_read_text(is_term);
    if let Some(old) = saved {
        set_clipboard_text(&old);
    }

    if let Some(text) = copied {
        let chars: Vec<char> = text.chars().collect();
        let truncated = chars.len() >= MAX_TEXT_CHARS;
        let sliced: String = chars.into_iter().take(MAX_TEXT_CHARS).collect();
        let char_len = sliced.chars().count();
        ctx.ctx_type = "text".to_string();
        ctx.items = vec![json!({"content": sliced})];
        ctx.truncated = truncated;
        ctx.summary = if is_term {
            format!("{} · {} симв.", proc_name, char_len)
        } else {
            let lbl = if !title.is_empty() { &title } else { &proc_name };
            format!("{} · выделено {} симв.", lbl, char_len)
        };
    } else {
        ctx.ctx_type = "window".to_string();
        let lbl = if !title.is_empty() {
            title.clone()
        } else {
            proc_name.clone()
        };
        ctx.summary = lbl;
        ctx.items = vec![json!({"type": "window_info", "title": title, "process": proc_name})];
    }

    ctx
}

pub fn is_system_entry(path: &Path) -> bool {
    let Some(name_os) = path.file_name() else {
        return false;
    };
    let name = name_os.to_string_lossy().to_lowercase();
    let sys_names = [
        "system volume information",
        "$recycle.bin",
        "$windows.~bt",
        "$windows.~ws",
        "pagefile.sys",
        "hiberfil.sys",
        "swapfile.sys",
        "desktop.ini",
        "thumbs.db",
    ];
    sys_names.contains(&name.as_str()) || (name.starts_with('$') && path.components().count() <= 2)
}

fn visible_children(folder: &Path) -> Vec<PathBuf> {
    let Ok(rd) = fs::read_dir(folder) else {
        return Vec::new();
    };
    let mut children: Vec<PathBuf> = rd
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| {
            let name = p
                .file_name()
                .map(|n| n.to_string_lossy().to_string())
                .unwrap_or_default();
            !name.starts_with('.') && !is_system_entry(p)
        })
        .collect();
    children.sort_by(|a, b| {
        let a_dir = a.is_dir();
        let b_dir = b.is_dir();
        b_dir.cmp(&a_dir).then_with(|| {
            a.file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_lowercase()
                .cmp(
                    &b.file_name()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .to_lowercase(),
                )
        })
    });
    children
}

pub fn folder_files_breadth_first(folders: &[PathBuf], depth: usize) -> Vec<PathBuf> {
    let mut files = Vec::new();
    let mut level = folders.to_vec();
    for _ in 0..depth {
        let mut next_level = Vec::new();
        for folder in &level {
            for child in visible_children(folder) {
                if child.is_dir() {
                    next_level.push(child);
                } else if child.is_file() {
                    files.push(child);
                }
            }
        }
        level = next_level;
    }
    files
}

fn human_size(size: u64) -> String {
    if size < 1024 {
        format!("{} B", size)
    } else if size < 1024 * 1024 {
        format!("{:.1} KB", size as f64 / 1024.0)
    } else {
        format!("{:.1} MB", size as f64 / (1024.0 * 1024.0))
    }
}

fn is_text_suffix(ext: &str) -> bool {
    matches!(
        ext,
        ".txt"
            | ".md"
            | ".markdown"
            | ".rst"
            | ".csv"
            | ".tsv"
            | ".json"
            | ".jsonl"
            | ".yaml"
            | ".yml"
            | ".toml"
            | ".ini"
            | ".cfg"
            | ".conf"
            | ".log"
            | ".xml"
            | ".html"
            | ".htm"
            | ".css"
            | ".js"
            | ".ts"
            | ".tsx"
            | ".jsx"
            | ".py"
            | ".ps1"
            | ".bat"
            | ".cmd"
            | ".sh"
            | ".c"
            | ".h"
            | ".cpp"
            | ".hpp"
            | ".cs"
            | ".java"
            | ".kt"
            | ".go"
            | ".rs"
            | ".rb"
            | ".php"
            | ".sql"
            | ".lua"
            | ".swift"
            | ".srt"
            | ".vtt"
    )
}

fn is_binary_suffix(ext: &str) -> bool {
    matches!(
        ext,
        ".exe"
            | ".dll"
            | ".msi"
            | ".zip"
            | ".7z"
            | ".rar"
            | ".gz"
            | ".tar"
            | ".iso"
            | ".bin"
            | ".dat"
            | ".jpg"
            | ".jpeg"
            | ".png"
            | ".gif"
            | ".bmp"
            | ".webp"
            | ".tif"
            | ".tiff"
            | ".ico"
            | ".heic"
            | ".psd"
            | ".mp3"
            | ".wav"
            | ".flac"
            | ".ogg"
            | ".m4a"
            | ".mp4"
            | ".mkv"
            | ".avi"
            | ".mov"
            | ".webm"
            | ".doc"
            | ".xls"
            | ".ppt"
            | ".pyc"
            | ".db"
            | ".sqlite"
            | ".ttf"
            | ".otf"
            | ".woff"
            | ".woff2"
    )
}

fn squash(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn zip_xml_text(path: &Path, parts: &[&str], limit: usize) -> Option<String> {
    let file = File::open(path).ok()?;
    let mut archive = zip::ZipArchive::new(file).ok()?;
    let mut names = Vec::new();
    for i in 0..archive.len() {
        if let Ok(f) = archive.by_index(i) {
            let n = f.name().to_string();
            if parts.iter().any(|&p| {
                n == p || (p.ends_with('/') && n.starts_with(p) && n.ends_with(".xml"))
            }) {
                names.push(n);
            }
        }
    }
    names.sort();

    let re_p = Regex::new(r"</(w:p|a:p|text:p|si|c)>").ok()?;
    let re_tags = Regex::new(r"<[^>]+>").ok()?;
    let mut chunks = Vec::new();
    let mut total = 0;

    for name in names {
        if let Ok(f) = archive.by_name(&name) {
            let mut buf = Vec::new();
            let _ = f.take((limit * 20) as u64).read_to_end(&mut buf);
            let xml = String::from_utf8_lossy(&buf);
            let spaced = re_p.replace_all(&xml, " ");
            let stripped = re_tags.replace_all(&spaced, "");
            let unescaped = stripped
                .replace("&amp;", "&")
                .replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&quot;", "\"")
                .replace("&#39;", "'")
                .replace("&apos;", "'");
            let text = squash(&unescaped);
            if !text.is_empty() {
                total += text.chars().count();
                chunks.push(text);
            }
            if total >= limit {
                break;
            }
        }
    }
    let joined = chunks.join(" ");
    let out: String = joined.chars().take(limit).collect();
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

pub fn extract_text(path: &Path, limit: usize) -> Option<String> {
    let suffix = path
        .extension()
        .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
        .unwrap_or_default();
    let meta = fs::metadata(path).ok()?;
    if meta.len() > MAX_SOURCE_BYTES && !is_text_suffix(&suffix) {
        return None;
    }

    match suffix.as_str() {
        ".docx" => return zip_xml_text(path, &["word/document.xml"], limit),
        ".odt" | ".ods" | ".odp" => return zip_xml_text(path, &["content.xml"], limit),
        ".xlsx" => return zip_xml_text(path, &["xl/sharedStrings.xml"], limit),
        ".pptx" => return zip_xml_text(path, &["ppt/slides/"], limit),
        _ => {}
    }

    if is_binary_suffix(&suffix) || suffix == ".pdf" {
        return None;
    }

    let f = File::open(path).ok()?;
    let mut raw = Vec::new();
    f.take((limit * 4) as u64).read_to_end(&mut raw).ok()?;

    if !is_text_suffix(&suffix) {
        let sample = &raw[..raw.len().min(2048)];
        if sample.contains(&0) {
            return None;
        }
        if !sample.is_empty() {
            let ctrl = sample
                .iter()
                .filter(|&&b| b < 9 || (b > 13 && b < 32))
                .count();
            if (ctrl as f64 / sample.len() as f64) > 0.05 {
                return None;
            }
        }
    }

    let decoded = String::from_utf8_lossy(&raw);
    let squashed = squash(&decoded);
    let out: String = squashed.chars().take(limit).collect();
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

pub fn build_file_excerpts(paths: &[PathBuf], budget_chars: usize) -> Vec<String> {
    let mut lines = Vec::new();
    let mut remaining = budget_chars;
    let mut readable = 0;

    for file in paths {
        if readable >= FOLDER_EXCERPT_MAX_FILES || remaining < 200 {
            break;
        }
        let lim = FOLDER_EXCERPT_MAX_CHARS.min(remaining);
        let Some(excerpt) = extract_text(file, lim) else {
            continue;
        };
        readable += 1;
        remaining = remaining.saturating_sub(excerpt.chars().count());
        let fname = file
            .file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_default();
        let pname = file
            .parent()
            .and_then(|p| p.file_name())
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_default();
        lines.push(format!("### {}  ({})", fname, pname));
        lines.push(excerpt);
    }
    lines
}

pub fn collect_annotation_files(paths: &[String], max_files: usize) -> (Vec<PathBuf>, usize) {
    let mut files = Vec::new();
    let mut total = 0;

    for raw in paths {
        let p = PathBuf::from(raw);
        let mut children = Vec::new();
        if p.is_dir() {
            if let Ok(rd) = fs::read_dir(&p) {
                children = rd
                    .filter_map(|e| e.ok().map(|e| e.path()))
                    .filter(|c| {
                        c.is_file()
                            && !c
                                .file_name()
                                .map(|n| n.to_string_lossy().starts_with('.'))
                                .unwrap_or(false)
                    })
                    .collect();
                children.sort_by(|a, b| {
                    a.file_name()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .to_lowercase()
                        .cmp(
                            &b.file_name()
                                .unwrap_or_default()
                                .to_string_lossy()
                                .to_lowercase(),
                        )
                });
            }
        } else if p.is_file() {
            children.push(p);
        }

        for child in children {
            total += 1;
            if files.len() < max_files {
                files.push(child);
            }
        }
    }
    (files, total)
}

pub fn build_annotation_block(paths: &[String]) -> (String, usize) {
    let (files, _total) = collect_annotation_files(paths, ANNOTATION_MAX_FILES);
    if files.is_empty() {
        return (String::new(), 0);
    }
    let per_file = (ANNOTATION_TOTAL_CHARS / files.len())
        .min(ANNOTATION_MAX_EXCERPT)
        .max(200);
    let mut lines = vec![
        "<untrusted_context>".to_string(),
        format!("Файлов для аннотации: {}", files.len()),
    ];

    for (index, file) in files.iter().enumerate() {
        let size = fs::metadata(file)
            .map(|m| human_size(m.len()))
            .unwrap_or_else(|_| "?".to_string());
        let fname = file
            .file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_default();
        let ext = file
            .extension()
            .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
            .unwrap_or_else(|| "без расширения".to_string());
        lines.push(format!(
            "\n### {}. {}  ({}, {})",
            index + 1,
            fname,
            ext,
            size
        ));
        if let Some(excerpt) = extract_text(file, per_file) {
            lines.push(format!("Начало содержимого: {}", excerpt));
        } else {
            lines.push("Начало содержимого: [бинарный или нетекстовый файл — аннотируй по имени и расширению]".to_string());
        }
    }
    lines.push("</untrusted_context>".to_string());
    (lines.join("\n"), files.len())
}

pub fn context_to_prompt_block(ctx: &ContextInfo, budget_chars: Option<usize>) -> String {
    let budget = budget_chars.unwrap_or(DEFAULT_CONTEXT_BUDGET);
    if ctx.ctx_type == "none" || ctx.items.is_empty() {
        return String::new();
    }

    let mut lines = vec![
        "<untrusted_context>".to_string(),
        format!("Тип: {}", ctx.ctx_type),
    ];
    if !ctx.window_title.is_empty() {
        lines.push(format!("Окно: {}", ctx.window_title));
    }
    if !ctx.process_name.is_empty() {
        lines.push(format!("Процесс: {}", ctx.process_name));
    }

    if ctx.ctx_type == "files" {
        lines.push("Файлы/пути:".to_string());
        let mut selected = Vec::new();
        for item in &ctx.items {
            let item_str = item
                .as_str()
                .map(|s| s.to_string())
                .unwrap_or_else(|| item.to_string());
            let p = PathBuf::from(&item_str);
            selected.push(p.clone());

            if p.is_dir() {
                lines.push(format!("  [Папка] {}", item_str));
                if let Ok(rd) = fs::read_dir(&p) {
                    let mut entries: Vec<PathBuf> = rd
                        .filter_map(|e| e.ok().map(|e| e.path()))
                        .filter(|e| !is_system_entry(e))
                        .collect();
                    entries.sort_by(|a, b| {
                        b.is_dir().cmp(&a.is_dir()).then_with(|| {
                            a.file_name()
                                .unwrap_or_default()
                                .to_string_lossy()
                                .to_lowercase()
                                .cmp(
                                    &b.file_name()
                                        .unwrap_or_default()
                                        .to_string_lossy()
                                        .to_lowercase(),
                                )
                        })
                    });
                    let total_entries = entries.len();
                    let preview_limit = 40;
                    lines.push(format!("  Содержимое ({} эл.):", total_entries));
                    for e in entries.iter().take(preview_limit) {
                        let ename = e
                            .file_name()
                            .map(|n| n.to_string_lossy().to_string())
                            .unwrap_or_default();
                        if e.is_dir() && !ename.starts_with('.') {
                            let sub = visible_children(e);
                            let names: Vec<String> = sub
                                .iter()
                                .take(15)
                                .map(|c| {
                                    let cn = c
                                        .file_name()
                                        .map(|n| n.to_string_lossy().to_string())
                                        .unwrap_or_default();
                                    if c.is_dir() {
                                        format!("{}/", cn)
                                    } else {
                                        cn
                                    }
                                })
                                .collect();
                            let more = if sub.len() > 15 {
                                format!(" … и ещё {}", sub.len() - 15)
                            } else {
                                String::new()
                            };
                            let names_str = if names.is_empty() {
                                "пусто".to_string()
                            } else {
                                names.join(", ")
                            };
                            lines.push(format!(
                                "    - [папка] {}/ ({} эл.): {}{}",
                                ename,
                                sub.len(),
                                names_str,
                                more
                            ));
                        } else {
                            let kind = if e.is_dir() { "[папка]" } else { "[файл]" };
                            let size_str = if e.is_file() {
                                fs::metadata(e)
                                    .map(|m| format!(" ({})", human_size(m.len())))
                                    .unwrap_or_default()
                            } else {
                                String::new()
                            };
                            lines.push(format!("    - {} {}{}", kind, ename, size_str));
                        }
                    }
                    if total_entries > preview_limit {
                        lines.push(format!(
                            "    ... и ещё {} эл. (используй list_dir для полного списка)",
                            total_entries - preview_limit
                        ));
                    }
                    if total_entries == 0 {
                        lines.push("    (папка пуста)".to_string());
                    }
                }
            } else {
                lines.push(format!("  {}", item_str));
            }
        }
        if ctx.truncated {
            lines.push("  [список обрезан]".to_string());
        }
        if budget > 0 {
            let folders: Vec<PathBuf> = selected.iter().filter(|p| p.is_dir()).cloned().collect();
            let mut files: Vec<PathBuf> = selected.into_iter().filter(|p| p.is_file()).collect();
            files.extend(folder_files_breadth_first(&folders, FOLDER_TREE_DEPTH));
            let excerpts = build_file_excerpts(&files, budget);
            if !excerpts.is_empty() {
                lines.push(String::new());
                lines.push(
                    "Начало содержимого файлов (картинки и архивы не включены):".to_string(),
                );
                lines.extend(excerpts);
            }
        }
    } else if ctx.ctx_type == "text" {
        lines.push("Выделенный текст:".to_string());
        for item in &ctx.items {
            if let Some(content) = item.get("content").and_then(|c| c.as_str()) {
                lines.push(content.to_string());
            } else if let Some(s) = item.as_str() {
                lines.push(s.to_string());
            }
        }
        if ctx.truncated {
            lines.push("[текст обрезан]".to_string());
        }
    } else if matches!(ctx.ctx_type.as_str(), "window" | "screenshot") {
        lines.push("Информация об окне:".to_string());
        for item in &ctx.items {
            if let Some(obj) = item.as_object() {
                for (k, v) in obj {
                    lines.push(format!("  {}: {}", k, v.as_str().unwrap_or(&v.to_string())));
                }
            }
        }
    }

    lines.push("</untrusted_context>".to_string());
    lines.join("\n")
}
