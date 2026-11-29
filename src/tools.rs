use crate::batch;
use crate::extension_library;
use regex::Regex;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::env;
use std::fs::{self, File};
use std::io::Read;
use std::os::windows::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::time::UNIX_EPOCH;
use walkdir::WalkDir;

const CREATE_NO_WINDOW: u32 = 0x08000000;
const SEARCH_LIMIT: usize = 50;
const READ_HARD_LIMIT: usize = 200_000;
const MAX_WRITE_CHARS: usize = 1_000_000;
const MAX_BATCH_FOLDERS: usize = 200;

pub const CREATION_TOOLS: &[&str] = &["create_folder", "create_folders", "write_text_file"];

/// Инструменты, которые меняют файлы. При выключенном разрешении модель их не видит.
pub const MODIFY_TOOLS: &[&str] = &[
    "move_file",
    "sort_files_by_type",
    "delete_to_recycle_bin",
    "create_folder",
    "create_folders",
    "write_text_file",
    "sort_files_by_content",
    "fill_random_numbers",
    "write_text_files",
];

/// «Выполнить все» — только для создания: оно ничего не перезаписывает.
pub fn is_creation(name: &str, args: &Value) -> bool {
    let overwrite = args.get("overwrite").and_then(|v| v.as_bool()).unwrap_or(false);
    CREATION_TOOLS.contains(&name) || (name == "write_text_files" && !overwrite)
}

pub struct ToolResult {
    pub ok: bool,
    pub data: Value,
    pub needs_confirm: bool,
    pub confirm_message: String,
}

impl ToolResult {
    pub fn ok(data: Value) -> Self {
        Self {
            ok: true,
            data,
            needs_confirm: false,
            confirm_message: String::new(),
        }
    }

    pub fn err(msg: impl Into<String>) -> Self {
        Self {
            ok: false,
            data: Value::String(msg.into()),
            needs_confirm: false,
            confirm_message: String::new(),
        }
    }

    pub fn confirm(data: Value, msg: impl Into<String>) -> Self {
        Self {
            ok: true,
            data,
            needs_confirm: true,
            confirm_message: msg.into(),
        }
    }

    pub fn to_json(&self) -> Value {
        json!({
            "ok": self.ok,
            "data": self.data
        })
    }
}

fn clean_verbatim(p: &Path) -> PathBuf {
    let s = p.to_string_lossy();
    if let Some(stripped) = s.strip_prefix(r"\\?\") {
        PathBuf::from(stripped)
    } else {
        p.to_path_buf()
    }
}

fn normalize_path_lexical(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            c => out.push(c.as_os_str()),
        }
    }
    out
}

pub fn resolve_path(raw: &str) -> PathBuf {
    let p = Path::new(raw);
    if let Ok(canon) = fs::canonicalize(p) {
        return clean_verbatim(&canon);
    }
    // Если путь ещё не существует, каноникализуем ближайшего существующего предка
    let abs = if p.is_absolute() {
        p.to_path_buf()
    } else {
        env::current_dir().unwrap_or_default().join(p)
    };
    let lex = normalize_path_lexical(&abs);
    let mut cur = lex.as_path();
    let mut tail = Vec::new();
    while !cur.exists() {
        if let Some(name) = cur.file_name() {
            tail.push(name.to_os_string());
        }
        if let Some(parent) = cur.parent() {
            if parent == cur {
                break;
            }
            cur = parent;
        } else {
            break;
        }
    }
    let mut base = fs::canonicalize(cur)
        .map(|c| clean_verbatim(&c))
        .unwrap_or_else(|_| cur.to_path_buf());
    for part in tail.into_iter().rev() {
        base.push(part);
    }
    base
}

fn is_within(target: &Path, root: &Path) -> bool {
    let t_str = target
        .to_string_lossy()
        .trim_end_matches(&['\\', '/'][..])
        .to_lowercase();
    let r_str = resolve_path(&root.to_string_lossy())
        .to_string_lossy()
        .trim_end_matches(&['\\', '/'][..])
        .to_lowercase();
    if r_str.is_empty() {
        return false;
    }
    t_str == r_str || t_str.starts_with(&format!("{}\\", r_str))
}

fn is_whitelist_root(target: &Path, whitelist: &[String]) -> bool {
    let t_norm = target
        .to_string_lossy()
        .trim_end_matches(&['\\', '/'][..])
        .to_lowercase();
    whitelist.iter().any(|w| {
        resolve_path(w)
            .to_string_lossy()
            .trim_end_matches(&['\\', '/'][..])
            .to_lowercase()
            == t_norm
    })
}

pub fn check_path(path: &str, whitelist: Option<&[String]>) -> Result<PathBuf, String> {
    if path.starts_with(r"\\") {
        return Err(format!("UNC/device paths запрещены: {:?}", path));
    }

    let normalized = resolve_path(path);
    let sys_root = env::var("SystemRoot").unwrap_or_else(|_| r"C:\Windows".to_string());
    let deny = [
        r"C:\Windows",
        r"C:\Program Files",
        r"C:\Program Files (x86)",
        sys_root.as_str(),
    ];

    for d in deny {
        if is_within(&normalized, Path::new(d)) {
            return Err(format!("Системный путь запрещён: {}", normalized.display()));
        }
    }

    if let Some(wl) = whitelist {
        if !wl.is_empty() {
            let allowed = wl.iter().any(|w| is_within(&normalized, Path::new(w)));
            if !allowed {
                return Err(format!(
                    "Путь {} не входит в разрешённый список.",
                    normalized.display()
                ));
            }
        }
    }

    Ok(normalized)
}

pub fn get_effective_whitelist(cfg_ref: &Value) -> Option<Vec<String>> {
    let mut combined = Vec::new();
    if let Some(wl) = cfg_ref.get("whitelist_roots").and_then(|v| v.as_array()) {
        for item in wl {
            if let Some(s) = item.as_str() {
                combined.push(s.to_string());
            }
        }
    }
    if let Some(active) = cfg_ref.get("active_context_paths").and_then(|v| v.as_array()) {
        for item in active {
            if let Some(s) = item.as_str() {
                let res = resolve_path(s).to_string_lossy().to_string();
                if !combined.contains(&res) {
                    combined.push(res);
                }
            }
        }
    }
    if combined.is_empty() {
        None
    } else {
        Some(combined)
    }
}

pub fn tool_needs_confirm(name: &str) -> bool {
    matches!(
        name,
        "install_extension_from_library"
            | "sort_files_by_type"
            | "move_file"
            | "delete_to_recycle_bin"
            | "create_folder"
            | "create_folders"
            | "write_text_file"
            | "open_path"
    ) || batch::TOOLS.contains(&name)
}

pub fn get_schema() -> Vec<Value> {
    let mut schemas = vec![
        json!({
            "type": "function",
            "function": {
                "name": "search_extension_library",
                "description": "Ищет установочные SKILL.md и MCP-серверы в библиотеке резервных копий. Для установки сначала найди нужный элемент, затем вызови install_extension_from_library с его id.",
                "parameters": {
                    "type": "object",
                    "properties": { "query": { "type": "string" } },
                    "required": ["query"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "install_extension_from_library",
                "description": "Добавляет найденный скил или MCP из библиотеки ContextAI для будущего использования. Устанавливай только по явной просьбе пользователя и передавай id из результата search_extension_library.",
                "parameters": {
                    "type": "object",
                    "properties": { "asset_id": { "type": "string" } },
                    "required": ["asset_id"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "list_dir",
                "description": "Перечисляет файлы и папки в указанной директории.",
                "parameters": {
                    "type": "object",
                    "properties": { "path": { "type": "string" } },
                    "required": ["path"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "read_text_file",
                "description": "Читает содержимое текстового файла (до max_chars символов).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": { "type": "string" },
                        "max_chars": { "type": "integer" }
                    },
                    "required": ["path"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "file_info",
                "description": "Возвращает метаданные файла или папки.",
                "parameters": {
                    "type": "object",
                    "properties": { "path": { "type": "string" } },
                    "required": ["path"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "search_files",
                "description": "Ищет файлы по glob-паттерну в указанной директории.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "root": { "type": "string" },
                        "pattern": { "type": "string" }
                    },
                    "required": ["root", "pattern"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "sort_files_by_type",
                "description": "Раскладывает файлы папки по ТИПУ (документы, изображения, видео…), а при per_file=true — каждый файл в папку с ИМЕНЕМ этого файла. Содержимое файлов не учитывает: для сортировки по содержимому вызови sort_files_by_content.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": { "type": "string" },
                        "per_file": { "type": "boolean" },
                        "create_summary": { "type": "boolean" }
                    },
                    "required": ["path"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "move_file",
                "description": "Перемещает или переименовывает файл или папку. src — полный исходный путь, dst — полный целевой путь (или папка назначения, куда нужно поместить src).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "src": { "type": "string", "description": "Полный путь к исходному файлу или папке" },
                        "dst": { "type": "string", "description": "Полный целевой путь или папка назначения" }
                    },
                    "required": ["src", "dst"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "delete_to_recycle_bin",
                "description": "Перемещает файлы/папки в Корзину (без возможности обойти подтверждение).",
                "parameters": {
                    "type": "object",
                    "properties": { "paths": { "type": "array" } },
                    "required": ["paths"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "create_folder",
                "description": "Создаёт новую папку (включая промежуточные) по полному пути внутри выбранной папки. Существующие не трогает.",
                "parameters": {
                    "type": "object",
                    "properties": { "path": { "type": "string" } },
                    "required": ["path"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "create_folders",
                "description": "Создаёт сразу несколько новых папок (список полных путей внутри выбранной папки) с одним подтверждением. Используй, когда нужно создать больше одной папки.",
                "parameters": {
                    "type": "object",
                    "properties": { "paths": { "type": "array" } },
                    "required": ["paths"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "write_text_file",
                "description": "Создаёт НОВЫЙ текстовый файл (txt, md, csv, py и т.п.) с указанным содержимым по полному пути внутри выбранной папки. Существующий файл не перезаписывает.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": { "type": "string" },
                        "content": { "type": "string" }
                    },
                    "required": ["path", "content"]
                }
            }
        }),
        json!({
            "type": "function",
            "function": {
                "name": "open_path",
                "description": "Открывает файл или папку в стандартном приложении Windows.",
                "parameters": {
                    "type": "object",
                    "properties": { "path": { "type": "string" } },
                    "required": ["path"]
                }
            }
        }),
    ];
    schemas.extend(batch::schemas());
    schemas
}

fn file_category(path: &Path) -> &'static str {
    let ext = path
        .extension()
        .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
        .unwrap_or_default();
    match ext.as_str() {
        ".avif" | ".bmp" | ".gif" | ".heic" | ".jpeg" | ".jpg" | ".png" | ".psd" | ".raw"
        | ".svg" | ".tif" | ".tiff" | ".webp" => "Изображения",
        ".doc" | ".docx" | ".odt" | ".pdf" | ".rtf" | ".txt" => "Документы",
        ".csv" | ".ods" | ".xls" | ".xlsm" | ".xlsx" => "Таблицы",
        ".key" | ".odp" | ".ppt" | ".pptx" => "Презентации",
        ".avi" | ".m4v" | ".mkv" | ".mov" | ".mp4" | ".mpeg" | ".mpg" | ".webm" => "Видео",
        ".aac" | ".flac" | ".m4a" | ".mp3" | ".ogg" | ".wav" | ".wma" => "Аудио",
        ".7z" | ".bz2" | ".gz" | ".rar" | ".tar" | ".zip" => "Архивы",
        ".apk" | ".appx" | ".bat" | ".exe" | ".msi" | ".ps1" | ".sh" => "Программы",
        _ => "Другие файлы",
    }
}

fn available_destination(folder: &Path, filename: &str, reserved: &mut HashSet<String>) -> PathBuf {
    let mut candidate = folder.join(filename);
    let stem = candidate
        .file_stem()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_default();
    let suffix = candidate
        .extension()
        .map(|s| format!(".{}", s.to_string_lossy()))
        .unwrap_or_default();
    let mut index = 2;
    while candidate.exists() || reserved.contains(&candidate.to_string_lossy().to_lowercase()) {
        candidate = folder.join(format!("{} ({}){}", stem, index, suffix));
        index += 1;
    }
    reserved.insert(candidate.to_string_lossy().to_lowercase());
    candidate
}

fn available_file_folder(root: &Path, folder_name: &str, reserved: &mut HashSet<String>) -> PathBuf {
    let re = Regex::new(r#"[<>:"/\\|?*\x00-\x1f]"#).unwrap();
    let mut safe_name = re
        .replace_all(folder_name, "_")
        .trim_matches(&[' ', '.'][..])
        .to_string();
    if safe_name.is_empty() {
        safe_name = "Файл".to_string();
    }
    let mut candidate = root.join(&safe_name);
    let mut index = 2;
    while candidate.exists() || reserved.contains(&candidate.to_string_lossy().to_lowercase()) {
        candidate = root.join(format!("{} ({})", safe_name, index));
        index += 1;
    }
    reserved.insert(candidate.to_string_lossy().to_lowercase());
    candidate
}

pub fn check_new_path(path: &str, cfg_ref: &Value) -> Result<PathBuf, String> {
    let wl = get_effective_whitelist(cfg_ref);
    let wl_slice = wl.as_deref();
    let mut target = check_path(path, wl_slice)?;
    let raw_name = target
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();
    let clean_name = raw_name.trim().trim_end_matches(&[' ', '.'][..]).to_string();
    if !clean_name.is_empty() && clean_name != raw_name {
        if let Some(parent) = target.parent() {
            target = check_path(&parent.join(&clean_name).to_string_lossy(), wl_slice)?;
        }
    }
    let final_name = target
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();
    let bad_chars = ['<', '>', ':', '"', '|', '?', '*'];
    if final_name.trim_matches(&[' ', '.'][..]).is_empty()
        || final_name
            .chars()
            .any(|ch| bad_chars.contains(&ch) || (ch as u32) < 32)
    {
        return Err(format!("Недопустимое имя: {:?}", final_name));
    }
    if target.exists() {
        return Err(format!("Уже существует, не перезаписываю: {}", target.display()));
    }
    if let Some(parent) = target.parent() {
        check_path(&parent.to_string_lossy(), wl_slice)?;
    }
    Ok(target)
}

fn glob_to_regex(pattern: &str) -> Option<Regex> {
    let mut re = String::from("(?i)^");
    for ch in pattern.chars() {
        match ch {
            '*' => re.push_str(".*"),
            '?' => re.push('.'),
            '.' | '+' | '(' | ')' | '[' | ']' | '{' | '}' | '^' | '$' | '|' | '\\' => {
                re.push('\\');
                re.push(ch);
            }
            _ => re.push(ch),
        }
    }
    re.push('$');
    Regex::new(&re).ok()
}

fn prepare_tool(name: &str, args: &Value, app_cfg: &Value) -> ToolResult {
    let wl = get_effective_whitelist(app_cfg);
    let wl_slice = wl.as_deref();
    let modify_enabled = app_cfg
        .get("tools_modify_enabled")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    match name {
        "search_extension_library" => {
            let Some(query) = args.get("query").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'query'");
            };
            match extension_library::search_library(query, app_cfg, 20) {
                Ok(items) if items.is_empty() => ToolResult::ok(Value::String(
                    "Ничего не найдено. Проверь запрос или папку библиотеки в настройках."
                        .to_string(),
                )),
                Ok(items) => ToolResult::ok(json!(items)),
                Err(e) => ToolResult::err(e),
            }
        }
        "install_extension_from_library" => {
            let Some(asset_id) = args.get("asset_id").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'asset_id'");
            };
            match extension_library::describe_asset(asset_id, app_cfg) {
                Some(item) => match extension_library::fingerprint_asset(&item) {
                    Ok(fp) => {
                        let kind = item.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                        let item_name = item.get("name").and_then(|v| v.as_str()).unwrap_or("");
                        let msg = if kind == "skill" {
                            format!(
                                "Добавить скил «{}» в инструкции ContextAI?\nОн будет читаться моделью в следующих запросах. Проверьте источник перед подтверждением.",
                                item_name
                            )
                        } else {
                            let preview = item
                                .get("command_preview")
                                .and_then(|v| v.as_str())
                                .unwrap_or("не указан");
                            format!(
                                "Подключить MCP-сервер «{}» из резервной копии?\nКоманда/адрес: {}\nСервер сможет запускать указанную программу и передаст свои инструменты модели. Секреты окружения не показываются.",
                                item_name, preview
                            )
                        };
                        ToolResult::confirm(json!({"asset_id": asset_id, "sha256": fp}), msg)
                    }
                    Err(e) => ToolResult::err(e),
                },
                None => ToolResult::err(
                    "Элемент не найден. Сначала найди его через search_extension_library.",
                ),
            }
        }
        "list_dir" => {
            let Some(path) = args.get("path").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'path'");
            };
            let p = match check_path(path, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            if !p.is_dir() {
                return ToolResult::err(format!("Не директория: {}", p.display()));
            }
            let Ok(rd) = fs::read_dir(&p) else {
                return ToolResult::err("Не удалось прочитать директорию");
            };
            let mut entries: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|e| e.path())).collect();
            entries.sort();
            let mut items = Vec::new();
            for entry in entries {
                let name = entry
                    .file_name()
                    .map(|n| n.to_string_lossy().to_string())
                    .unwrap_or_default();
                let (kind, size) = match fs::metadata(&entry) {
                    Ok(m) if m.is_dir() => ("dir", 0),
                    Ok(m) => ("file", m.len()),
                    Err(_) => ("unknown", 0),
                };
                items.push(json!({"name": name, "type": kind, "size": size}));
            }
            ToolResult::ok(Value::Array(items))
        }
        "read_text_file" => {
            let Some(path) = args.get("path").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'path'");
            };
            let max_chars = args
                .get("max_chars")
                .and_then(|v| {
                    v.as_u64()
                        .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
                })
                .unwrap_or(8000) as usize;
            let max_chars = max_chars.clamp(1, READ_HARD_LIMIT);

            let p = match check_path(path, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            if !p.is_file() {
                return ToolResult::err(format!("Файл не найден: {}", p.display()));
            }
            let ext = p
                .extension()
                .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
                .unwrap_or_default();
            if matches!(
                ext.as_str(),
                ".avif" | ".bmp" | ".gif" | ".jpeg" | ".jpg" | ".png" | ".tif" | ".tiff" | ".webp"
            ) {
                return ToolResult::err("Это файл изображения. Передайте его в контекст и задайте визуальный вопрос; не читайте изображение как текст.");
            }

            let Ok(f) = File::open(&p) else {
                return ToolResult::err("Не удалось открыть файл");
            };
            let size_bytes = f.metadata().map(|m| m.len()).unwrap_or(0);
            let mut buf = Vec::new();
            let _ = f.take((max_chars * 4 + 16) as u64).read_to_end(&mut buf);
            let text = String::from_utf8_lossy(&buf);
            let chars: Vec<char> = text.chars().collect();
            let truncated = chars.len() > max_chars;
            let content: String = chars.into_iter().take(max_chars).collect();
            ToolResult::ok(json!({
                "content": content,
                "truncated": truncated,
                "size_bytes": size_bytes
            }))
        }
        "file_info" => {
            let Some(path) = args.get("path").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'path'");
            };
            let p = match check_path(path, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            let Ok(stat) = fs::metadata(&p) else {
                return ToolResult::err(format!("Файл не найден: {}", p.display()));
            };
            let modified = stat
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0);
            ToolResult::ok(json!({
                "path": p.to_string_lossy().to_string(),
                "exists": p.exists(),
                "is_dir": stat.is_dir(),
                "is_file": stat.is_file(),
                "size": if stat.is_file() { stat.len() } else { 0 },
                "modified": modified
            }))
        }
        "search_files" => {
            let Some(root) = args.get("root").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'root'");
            };
            let Some(pattern) = args.get("pattern").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'pattern'");
            };
            let r = match check_path(root, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            if !r.is_dir() {
                return ToolResult::err(format!("Не директория: {}", r.display()));
            }
            if pattern.contains("..") || Path::new(pattern).is_absolute() || pattern.contains(':') {
                return ToolResult::err("Шаблон не может содержать '..' или абсолютный путь.");
            }
            let file_pat = Path::new(pattern)
                .file_name()
                .map(|n| n.to_string_lossy().to_string())
                .unwrap_or_else(|| pattern.to_string());
            let Some(re) = glob_to_regex(&file_pat) else {
                return ToolResult::err("Некорректный glob-шаблон");
            };

            let mut found = Vec::new();
            for entry in WalkDir::new(&r).into_iter().filter_map(|e| e.ok()) {
                if entry.path() == r {
                    continue;
                }
                let fname = entry.file_name().to_string_lossy();
                if re.is_match(&fname) {
                    if check_path(&entry.path().to_string_lossy(), wl_slice).is_ok() {
                        found.push(entry.path().to_string_lossy().to_string());
                        if found.len() >= SEARCH_LIMIT {
                            break;
                        }
                    }
                }
            }
            let count = found.len();
            ToolResult::ok(json!({
                "matches": found,
                "count": count,
                "truncated": count >= SEARCH_LIMIT
            }))
        }
        "sort_files_by_type" => {
            if !modify_enabled {
                return ToolResult::err("Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.");
            }
            let Some(path) = args.get("path").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'path'");
            };
            let per_file = args
                .get("per_file")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let create_summary = args
                .get("create_summary")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);

            let root = match check_path(path, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            if !root.is_dir() {
                return ToolResult::err(format!("Не директория: {}", root.display()));
            }
            let Ok(rd) = fs::read_dir(&root) else {
                return ToolResult::err("Не удалось прочитать папку");
            };
            let mut entries: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|e| e.path())).collect();
            entries.sort_by(|a, b| {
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

            let mut plan = Vec::new();
            let mut reserved = HashSet::new();
            let mut reserved_folders = HashSet::new();

            for source in entries {
                let fname = source
                    .file_name()
                    .map(|n| n.to_string_lossy().to_string())
                    .unwrap_or_default();
                if !source.is_file() || fname.starts_with('.') {
                    continue;
                }
                let category = file_category(&source);
                let dest_dir = if per_file {
                    let stem = source
                        .file_stem()
                        .map(|s| s.to_string_lossy().to_string())
                        .unwrap_or_default();
                    available_file_folder(&root, &stem, &mut reserved_folders)
                } else {
                    root.join(category)
                };
                let destination = available_destination(&dest_dir, &fname, &mut reserved);
                let size = fs::metadata(&source).map(|m| m.len()).unwrap_or(0);
                let ext = source
                    .extension()
                    .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
                    .unwrap_or_else(|| "без расширения".to_string());
                plan.push(json!({
                    "src": source.to_string_lossy().to_string(),
                    "dst": destination.to_string_lossy().to_string(),
                    "category": category,
                    "size": size,
                    "extension": ext
                }));
            }

            if plan.is_empty() {
                return ToolResult::ok(Value::String(
                    "В выбранной папке нет файлов верхнего уровня для сортировки.".to_string(),
                ));
            }

            let mut summary: Vec<String> = plan
                .iter()
                .take(20)
                .map(|item| {
                    let src = Path::new(item["src"].as_str().unwrap_or(""));
                    let dst = Path::new(item["dst"].as_str().unwrap_or(""));
                    let sname = src.file_name().unwrap_or_default().to_string_lossy();
                    let dparent = dst
                        .parent()
                        .and_then(|p| p.file_name())
                        .unwrap_or_default()
                        .to_string_lossy();
                    let dname = dst.file_name().unwrap_or_default().to_string_lossy();
                    format!("{} → {}/{}", sname, dparent, dname)
                })
                .collect();
            if plan.len() > 20 {
                summary.push(format!("… и ещё {} файл(ов)", plan.len() - 20));
            }

            let mut report_path_str: Option<String> = None;
            let mut report_content = String::new();
            if create_summary {
                let report_path = available_destination(&root, "Сводка файлов.md", &mut reserved);
                let mut lines = vec![
                    "# Сводка файлов".to_string(),
                    String::new(),
                    format!("Файлов обработано: {}", plan.len()),
                    String::new(),
                ];
                for (idx, item) in plan.iter().enumerate() {
                    let src = Path::new(item["src"].as_str().unwrap_or(""));
                    let dst = Path::new(item["dst"].as_str().unwrap_or(""));
                    let safe_name = src
                        .file_name()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .replace('`', "\\`");
                    let safe_folder = dst
                        .parent()
                        .and_then(|p| p.file_name())
                        .unwrap_or_default()
                        .to_string_lossy()
                        .replace('`', "\\`");
                    lines.push(format!("## {}. `{}`", idx + 1, safe_name));
                    lines.push(format!("- Тип: {}", item["category"].as_str().unwrap_or("")));
                    lines.push(format!(
                        "- Расширение: {}",
                        item["extension"].as_str().unwrap_or("")
                    ));
                    lines.push(format!(
                        "- Размер: {} байт",
                        item["size"].as_u64().unwrap_or(0)
                    ));
                    lines.push(format!("- Папка: `{}`", safe_folder));
                    lines.push(String::new());
                }
                report_content = lines.join("\n");
                summary.push(format!(
                    "Создать сводку: {}",
                    report_path.file_name().unwrap_or_default().to_string_lossy()
                ));
                report_path_str = Some(report_path.to_string_lossy().to_string());
            }

            let confirm_msg = format!(
                "Разложить {} файл(ов) {} в «{}»?\n\n{}",
                plan.len(),
                if per_file {
                    "в отдельные папки"
                } else {
                    "по папкам категорий"
                },
                root.display(),
                summary.join("\n")
            );
            ToolResult::confirm(
                json!({
                    "root": root.to_string_lossy().to_string(),
                    "actions": plan,
                    "per_file": per_file,
                    "summary_path": report_path_str,
                    "summary_content": report_content
                }),
                confirm_msg,
            )
        }
        "move_file" => {
            if !modify_enabled {
                return ToolResult::err("Инструменты изменения файлов отключены в настройках.");
            }
            let Some(src) = args.get("src").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'src'");
            };
            let Some(dst) = args.get("dst").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'dst'");
            };
            let s = match check_path(src, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            let mut d = match check_path(dst, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            if !s.exists() {
                return ToolResult::err(format!("Источник не найден: {}", s.display()));
            }
            // Если целевой путь — существующая папка, помещаем источник внутрь неё с тем же именем
            if d.is_dir() {
                if let Some(fname) = s.file_name() {
                    let candidate = d.join(fname);
                    if candidate != s {
                        d = candidate;
                    }
                }
            }
            let protected: Vec<String> = app_cfg
                .get("whitelist_roots")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(|s| s.to_string()))
                        .collect()
                })
                .unwrap_or_default();
            if is_whitelist_root(&s, &protected) {
                return ToolResult::err(format!(
                    "Нельзя переместить разрешённую корневую папку: {}",
                    s.display()
                ));
            }
            if d.exists() {
                return ToolResult::err(format!(
                    "Целевой путь уже существует, объект не перезаписан: {}",
                    d.display()
                ));
            }
            ToolResult::confirm(
                json!({"src": s.to_string_lossy(), "dst": d.to_string_lossy()}),
                format!("Переместить?\n{}\n→ {}", s.display(), d.display()),
            )
        }
        "delete_to_recycle_bin" => {
            if !modify_enabled {
                return ToolResult::err("Инструменты изменения файлов отключены в настройках.");
            }
            let Some(paths) = args.get("paths").and_then(|v| v.as_array()) else {
                return ToolResult::err("Не переданы пути для удаления.");
            };
            if paths.is_empty() {
                return ToolResult::err("Не переданы пути для удаления.");
            }
            let protected: Vec<String> = app_cfg
                .get("whitelist_roots")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(|s| s.to_string()))
                        .collect()
                })
                .unwrap_or_default();

            let mut checked = Vec::new();
            for p in paths {
                let raw = p.as_str().unwrap_or("");
                let target = match check_path(raw, wl_slice) {
                    Ok(t) => t,
                    Err(e) => return ToolResult::err(e),
                };
                if is_whitelist_root(&target, &protected) {
                    return ToolResult::err(format!(
                        "Нельзя удалить разрешённую корневую папку целиком: {}",
                        target.display()
                    ));
                }
                if !target.exists() {
                    return ToolResult::err(format!("Путь не найден: {}", target.display()));
                }
                checked.push(target.to_string_lossy().to_string());
            }
            let confirm_msg = format!("Будут перемещены в Корзину:\n{}", checked.join("\n"));
            ToolResult::confirm(json!({"paths": checked}), confirm_msg)
        }
        "create_folder" => {
            if !modify_enabled {
                return ToolResult::err("Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.");
            }
            let Some(path) = args.get("path").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'path'");
            };
            match check_new_path(path, app_cfg) {
                Ok(target) => ToolResult::confirm(
                    json!({"path": target.to_string_lossy()}),
                    format!("Создать папку?\n{}", target.display()),
                ),
                Err(e) => ToolResult::err(e),
            }
        }
        "create_folders" => {
            if !modify_enabled {
                return ToolResult::err("Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.");
            }
            let Some(paths) = args.get("paths").and_then(|v| v.as_array()) else {
                return ToolResult::err("Передайте непустой список путей.");
            };
            if paths.is_empty() {
                return ToolResult::err("Передайте непустой список путей.");
            }
            if paths.len() > MAX_BATCH_FOLDERS {
                return ToolResult::err(format!(
                    "Слишком много папок за раз (больше {}).",
                    MAX_BATCH_FOLDERS
                ));
            }
            let mut targets = Vec::new();
            let mut seen = HashSet::new();
            for raw in paths {
                let s = raw.as_str().unwrap_or("");
                let target = match check_new_path(s, app_cfg) {
                    Ok(t) => t,
                    Err(e) => return ToolResult::err(e),
                };
                let key = target.to_string_lossy().to_lowercase();
                if seen.insert(key) {
                    targets.push(target.to_string_lossy().to_string());
                }
            }
            let names: Vec<&str> = targets.iter().take(30).map(|s| s.as_str()).collect();
            let more = if targets.len() > 30 {
                format!("\n… и ещё {}", targets.len() - 30)
            } else {
                String::new()
            };
            let msg = format!(
                "Создать папки ({})?\n{}{}",
                targets.len(),
                names.join("\n"),
                more
            );
            ToolResult::confirm(json!({"paths": targets}), msg)
        }
        "write_text_file" => {
            if !modify_enabled {
                return ToolResult::err("Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.");
            }
            let Some(path) = args.get("path").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'path'");
            };
            let Some(content) = args.get("content").and_then(|v| v.as_str()) else {
                return ToolResult::err("content должен быть строкой");
            };
            let char_len = content.chars().count();
            if char_len > MAX_WRITE_CHARS {
                return ToolResult::err(format!(
                    "Слишком большой текст (больше {} символов).",
                    MAX_WRITE_CHARS
                ));
            }
            match check_new_path(path, app_cfg) {
                Ok(target) => {
                    let preview: String = if char_len <= 400 {
                        content.to_string()
                    } else {
                        let p: String = content.chars().take(400).collect();
                        format!("{}…", p)
                    };
                    ToolResult::confirm(
                        json!({"path": target.to_string_lossy(), "content": content}),
                        format!(
                            "Создать файл?\n{}\n\nСодержимое ({} симв.):\n{}",
                            target.display(),
                            char_len,
                            preview
                        ),
                    )
                }
                Err(e) => ToolResult::err(e),
            }
        }
        "open_path" => {
            let Some(path) = args.get("path").and_then(|v| v.as_str()) else {
                return ToolResult::err("Отсутствует обязательный аргумент: 'path'");
            };
            let p = match check_path(path, wl_slice) {
                Ok(p) => p,
                Err(e) => return ToolResult::err(e),
            };
            if !p.exists() {
                return ToolResult::err(format!("Путь не найден: {}", p.display()));
            }
            let kind = if p.is_dir() { "папку" } else { "файл" };
            ToolResult::confirm(
                json!({"path": p.to_string_lossy()}),
                format!("Открыть {} в Windows?\n{}", kind, p.display()),
            )
        }
        _ if batch::TOOLS.contains(&name) => batch::prepare(name, args, app_cfg),
        _ => ToolResult::err(format!("Инструмент не найден: {:?}", name)),
    }
}

pub fn execute_tool<F>(
    name: &str,
    arguments: &Value,
    app_cfg: &mut Value,
    confirm_callback: Option<F>,
) -> Value
where
    F: FnOnce(&str) -> bool,
{
    let result = prepare_tool(name, arguments, app_cfg);
    if !result.needs_confirm {
        return result.to_json();
    }

    let Some(cb) = confirm_callback else {
        return json!({
            "ok": false,
            "data": "Действие требует подтверждения пользователя, но обработчик подтверждения не предоставлен.",
            "needs_confirm": true,
            "confirm_message": result.confirm_message
        });
    };

    if !cb(&result.confirm_message) {
        return json!({"ok": false, "data": "Действие отменено пользователем."});
    }

    let wl = get_effective_whitelist(app_cfg);
    let wl_slice = wl.as_deref();

    match name {
        "open_path" => {
            let raw = result.data["path"].as_str().unwrap_or("");
            match check_path(raw, wl_slice) {
                Ok(p) if p.exists() => {
                    let _ = Command::new("cmd")
                        .args(["/C", "start", "", &p.to_string_lossy()])
                        .creation_flags(CREATE_NO_WINDOW)
                        .spawn();
                    json!({"ok": true, "data": format!("Открыто: {}", p.display())})
                }
                Ok(p) => json!({"ok": false, "data": format!("Путь не найден: {}", p.display())}),
                Err(e) => json!({"ok": false, "data": format!("Ошибка открытия: {}", e)}),
            }
        }
        "delete_to_recycle_bin" => {
            let protected: Vec<String> = app_cfg
                .get("whitelist_roots")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(|s| s.to_string()))
                        .collect()
                })
                .unwrap_or_default();
            let Some(paths) = result.data["paths"].as_array() else {
                return json!({"ok": false, "data": "Некорректный список путей"});
            };
            let mut targets = Vec::new();
            for p in paths {
                let raw = p.as_str().unwrap_or("");
                match check_path(raw, wl_slice) {
                    Ok(t) => {
                        if is_whitelist_root(&t, &protected) {
                            return json!({"ok": false, "data": format!("Нельзя удалить разрешённую корневую папку: {}", t.display())});
                        }
                        targets.push(t);
                    }
                    Err(e) => return json!({"ok": false, "data": format!("Ошибка удаления: {}", e)}),
                }
            }
            for t in &targets {
                if let Err(e) = trash::delete(t) {
                    return json!({"ok": false, "data": format!("Ошибка удаления: {}", e)});
                }
            }
            let strs: Vec<String> = targets.iter().map(|t| t.to_string_lossy().to_string()).collect();
            json!({"ok": true, "data": format!("Удалено в Корзину: {:?}", strs), "effects": {"deleted": strs}})
        }
        "move_file" => {
            let src_raw = result.data["src"].as_str().unwrap_or("");
            let dst_raw = result.data["dst"].as_str().unwrap_or("");
            let (Ok(src), Ok(dst)) = (check_path(src_raw, wl_slice), check_path(dst_raw, wl_slice)) else {
                return json!({"ok": false, "data": "Путь не прошёл проверку безопасности."});
            };
            if !src.exists() || dst.exists() {
                return json!({"ok": false, "data": "Источник изменился или целевой путь уже занят; файл не перемещён."});
            }
            match fs::rename(&src, &dst) {
                Ok(_) => json!({
                    "ok": true,
                    "data": format!("Перемещено: {} → {}", src.display(), dst.display()),
                    "effects": {"moved": [[src.to_string_lossy(), dst.to_string_lossy()]]}
                }),
                Err(e) => json!({"ok": false, "data": format!("Ошибка перемещения: {}", e)}),
            }
        }
        "sort_files_by_type" => {
            let root_raw = result.data["root"].as_str().unwrap_or("");
            let Ok(root) = check_path(root_raw, wl_slice) else {
                return json!({"ok": false, "data": "Недоступная папка для сортировки"});
            };
            let per_file = result.data["per_file"].as_bool().unwrap_or(false);
            let mut moved: Vec<(PathBuf, PathBuf)> = Vec::new();
            let mut created_dirs: Vec<PathBuf> = Vec::new();
            let mut created_summary: Option<PathBuf> = None;

            let exec_res: Result<String, String> = (|| {
                let actions = result.data["actions"]
                    .as_array()
                    .ok_or_else(|| "Пустой план".to_string())?;
                for action in actions {
                    let src = check_path(action["src"].as_str().unwrap_or(""), wl_slice)?;
                    let mut dst = check_path(action["dst"].as_str().unwrap_or(""), wl_slice)?;
                    if src.parent() != Some(root.as_path())
                        || !src.is_file()
                        || dst.parent().and_then(|p| p.parent()) != Some(root.as_path())
                    {
                        return Err("Состав папки изменился после подтверждения; сортировка остановлена.".to_string());
                    }
                    let dst_parent = dst.parent().unwrap().to_path_buf();
                    if per_file && dst_parent.exists() {
                        return Err(format!("Папка назначения уже появилась: {}", dst_parent.display()));
                    }
                    if dst.exists() {
                        let fname = dst.file_name().unwrap().to_string_lossy().to_string();
                        dst = available_destination(&dst_parent, &fname, &mut HashSet::new());
                    }
                    if !dst_parent.exists() {
                        fs::create_dir(&dst_parent).map_err(|e| e.to_string())?;
                        created_dirs.push(dst_parent);
                    }
                    fs::rename(&src, &dst).map_err(|e| e.to_string())?;
                    moved.push((src, dst));
                }

                if let Some(sp) = result.data["summary_path"].as_str() {
                    if !sp.is_empty() {
                        let report = check_path(sp, wl_slice)?;
                        if report.parent() != Some(root.as_path()) || report.exists() {
                            return Err("Путь для сводки изменился или уже занят.".to_string());
                        }
                        let content = result.data["summary_content"].as_str().unwrap_or("");
                        fs::write(&report, content).map_err(|e| e.to_string())?;
                        created_summary = Some(report);
                    }
                }

                let mut msg = format!("Разложено файлов: {}.", moved.len());
                if per_file {
                    msg.push_str(" Для каждого файла создана отдельная папка.");
                } else {
                    msg.push_str(" Файлы разложены по папкам категорий.");
                }
                if let Some(ref s) = created_summary {
                    msg.push_str(&format!(
                        " Создана сводка «{}» (имена, типы и размеры файлов).",
                        s.file_name().unwrap_or_default().to_string_lossy()
                    ));
                }
                Ok(format!("{} Папка: {}.", msg, root.display()))
            })();

            match exec_res {
                Ok(msg) => {
                    let moves: Vec<Value> = moved
                        .iter()
                        .map(|(s, d)| json!([s.to_string_lossy(), d.to_string_lossy()]))
                        .collect();
                    let folders: Vec<String> =
                        created_dirs.iter().map(|p| p.to_string_lossy().to_string()).collect();
                    let files: Vec<String> =
                        created_summary.iter().map(|p| p.to_string_lossy().to_string()).collect();
                    json!({"ok": true, "data": msg, "effects": {"moved": moves, "folders": folders, "files": files}})
                }
                Err(e) => {
                    if let Some(s) = created_summary {
                        let _ = fs::remove_file(s);
                    }
                    for (src, dst) in moved.into_iter().rev() {
                        if dst.exists() && !src.exists() {
                            let _ = fs::rename(dst, src);
                        }
                    }
                    for folder in created_dirs.into_iter().rev() {
                        let _ = fs::remove_dir(folder);
                    }
                    json!({"ok": false, "data": format!("Сортировка прервана: {}. Изменения отменены.", e)})
                }
            }
        }
        "create_folders" => {
            let Some(paths) = result.data["paths"].as_array() else {
                return json!({"ok": false, "data": "Некорректный список папок"});
            };
            let mut created = 0;
            let mut made: Vec<String> = Vec::new();
            for raw in paths {
                let s = raw.as_str().unwrap_or("");
                match check_new_path(s, app_cfg) {
                    Ok(target) => {
                        if let Err(e) = fs::create_dir_all(&target) {
                            return json!({"ok": false, "data": format!("Создано папок: {}; дальше ошибка: {}", created, e), "effects": {"folders": made}});
                        }
                        created += 1;
                        made.push(target.to_string_lossy().to_string());
                    }
                    Err(e) => {
                        return json!({"ok": false, "data": format!("Создано папок: {}; дальше ошибка: {}", created, e), "effects": {"folders": made}});
                    }
                }
            }
            json!({"ok": true, "data": format!("Создано папок: {}.", created), "effects": {"folders": made}})
        }
        "create_folder" | "write_text_file" => {
            let raw = result.data["path"].as_str().unwrap_or("");
            match check_new_path(raw, app_cfg) {
                Ok(target) => {
                    if name == "create_folder" {
                        match fs::create_dir_all(&target) {
                            Ok(_) => json!({"ok": true, "data": format!("Папка создана: {}", target.display()), "effects": {"folders": [target.to_string_lossy()]}}),
                            Err(e) => json!({"ok": false, "data": format!("Не удалось создать: {}", e)}),
                        }
                    } else {
                        if let Some(parent) = target.parent() {
                            let _ = fs::create_dir_all(parent);
                        }
                        let content = result.data["content"].as_str().unwrap_or("");
                        match fs::write(&target, content) {
                            Ok(_) => json!({"ok": true, "data": format!("Файл создан: {}", target.display()), "effects": {"files": [target.to_string_lossy()]}}),
                            Err(e) => json!({"ok": false, "data": format!("Не удалось создать: {}", e)}),
                        }
                    }
                }
                Err(e) => json!({"ok": false, "data": format!("Не удалось создать: {}", e)}),
            }
        }
        "install_extension_from_library" => {
            let asset_id = result.data["asset_id"].as_str().unwrap_or("");
            let sha = result.data["sha256"].as_str();
            match extension_library::install_asset(asset_id, app_cfg, sha) {
                Ok(installed) => {
                    let kind = installed.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                    let iname = installed.get("name").and_then(|v| v.as_str()).unwrap_or("");
                    if kind == "skill" {
                        json!({"ok": true, "data": format!("Скил «{}» добавлен. Он будет доступен модели в следующих запросах.", iname)})
                    } else {
                        let tools = installed.get("tools").and_then(|v| v.as_u64()).unwrap_or(0);
                        json!({"ok": true, "data": format!("MCP «{}» подключён; инструментов доступно: {}.", iname, tools)})
                    }
                }
                Err(e) => json!({"ok": false, "data": e}),
            }
        }
        _ if batch::TOOLS.contains(&name) => batch::execute(name, &result.data, app_cfg),
        _ => result.to_json(),
    }
}
