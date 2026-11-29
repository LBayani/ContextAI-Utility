//! Действия сразу над многими файлами.
//!
//! Модель выбирает инструмент и параметры, а работу с каждым файлом выполняет
//! программа: сама читает, проверяет, переносит и после этого сверяет диск.
//! На весь список — одно подтверждение, при сбое всё возвращается назад.

use crate::config;
use crate::tools::{check_new_path, check_path, get_effective_whitelist, ToolResult};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::hash_map::RandomState;
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::hash::{BuildHasher, Hasher};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

pub const TOOLS: &[&str] = &["sort_files_by_content", "write_text_files", "fill_random_numbers"];

const MAX_FILES: usize = 500;
/// Файл длиннее этого именем папки быть не может.
const MAX_LABEL_BYTES: u64 = 4096;
const MAX_LABEL_CHARS: usize = 100;
const MAX_REPLACE_BYTES: u64 = 1024 * 1024;
const MAX_TOTAL_CHARS: usize = 2_000_000;
const KEEP_BACKUPS: usize = 30;
const PREVIEW: usize = 20;

/// Для обработки папки целиком: по умолчанию только .txt.
const FOLDER_EXTS: &[&str] = &["txt", "md", "log", "csv"];
/// Что можно заменить: текст, а не программы и документы Office.
const EDITABLE_EXTS: &[&str] = &[
    "txt", "md", "log", "csv", "tsv", "json", "xml", "yaml", "yml", "toml", "ini", "cfg", "html",
    "css", "js", "ts", "py", "rs", "srt", "sql",
];

pub fn schemas() -> Vec<Value> {
    let tool = |name: &str, description: &str, properties: Value, required: Value| {
        json!({"type": "function", "function": {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}
        }})
    };
    vec![
        tool(
            "sort_files_by_content",
            "Раскладывает ВСЕ текстовые файлы папки по подпапкам, названным точно так же, как содержимое файла (например, число внутри файла). Программа сама читает файлы, создаёт папки и перемещает. Только если пользователь просит папки с именами по содержимому; для общей просьбы «отсортируй» или «наведи порядок» не подходит. Вызови один раз; create_folder, move_file и чтение файлов не нужны.",
            json!({"path": {"type": "string", "description": "Полный путь к папке с файлами"}}),
            json!(["path"]),
        ),
        tool(
            "fill_random_numbers",
            "Записывает в КАЖДЫЙ существующий файл .txt папки одно случайное целое число от min до max вместо прежнего содержимого. Числа создаёт программа, не придумывай их сам. Вызови один раз на всю папку.",
            json!({
                "path": {"type": "string", "description": "Полный путь к папке с файлами"},
                "min": {"type": "integer"},
                "max": {"type": "integer"},
                "unique": {"type": "boolean", "description": "Без повторов (по умолчанию true)"}
            }),
            json!(["path", "min", "max"]),
        ),
        tool(
            "write_text_files",
            "Создаёт сразу несколько текстовых файлов или меняет содержимое существующих за одно подтверждение. Используй, когда файлов больше одного или нужно изменить существующий файл. Чтобы заменить содержимое, передай overwrite=true: прежнее сохранится в резервной копии.",
            json!({
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Полный путь к файлу"},
                            "content": {"type": "string"}
                        },
                        "required": ["path", "content"]
                    }
                },
                "overwrite": {"type": "boolean"}
            }),
            json!(["files"]),
        ),
    ]
}

pub fn prepare(name: &str, args: &Value, cfg: &Value) -> ToolResult {
    let enabled = cfg.get("tools_modify_enabled").and_then(Value::as_bool);
    if enabled != Some(true) {
        return ToolResult::err("Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.");
    }
    let result = match name {
        "sort_files_by_content" => prepare_sort(args, cfg),
        "fill_random_numbers" => prepare_random(args, cfg),
        "write_text_files" => prepare_write(args, cfg),
        _ => Err(format!("Инструмент не найден: {name:?}")),
    };
    result.unwrap_or_else(ToolResult::err)
}

pub fn execute(name: &str, data: &Value, cfg: &Value) -> Value {
    let result = match name {
        "sort_files_by_content" => execute_sort(data, cfg),
        _ => execute_write(data, cfg),
    };
    result.unwrap_or_else(|e| json!({"ok": false, "data": e}))
}

// ─── Общее ──────────────────────────────────────────────────────────────────

fn checked(path: &str, cfg: &Value) -> Result<PathBuf, String> {
    let whitelist = get_effective_whitelist(cfg);
    check_path(&absolute(path, cfg), whitelist.as_deref())
}

/// Модели иногда передают только имя файла. Если выбрана ровно одна папка,
/// считаем имя относительно неё, а не рабочей папки программы.
fn absolute(path: &str, cfg: &Value) -> String {
    let path = path.trim();
    if Path::new(path).is_absolute() || path.is_empty() {
        return path.to_string();
    }
    let folders: Vec<&str> = cfg
        .get("active_context_paths")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .filter(|p| Path::new(p).is_dir())
        .collect();
    match folders.as_slice() {
        [one] => Path::new(one).join(path).to_string_lossy().into_owned(),
        _ => path.to_string(),
    }
}

fn folder_arg(args: &Value, cfg: &Value) -> Result<PathBuf, String> {
    let path = args
        .get("path")
        .and_then(Value::as_str)
        .filter(|p| !p.trim().is_empty())
        .ok_or("Отсутствует обязательный аргумент: 'path'")?;
    let root = checked(path, cfg)?;
    if root.is_dir() {
        Ok(root)
    } else {
        Err(format!("Не папка: {}", root.display()))
    }
}

fn extension(path: &Path) -> String {
    path.extension()
        .map(|e| e.to_string_lossy().to_lowercase())
        .unwrap_or_default()
}

fn file_name(path: &Path) -> String {
    path.file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default()
}

fn parent_name(path: &Path) -> String {
    path.parent().map(file_name).unwrap_or_default()
}

/// Текстовые файлы верхнего уровня (по умолчанию только .txt), без скрытых и ссылок.
fn text_files(root: &Path, args: &Value) -> Result<Vec<PathBuf>, String> {
    let mut wanted: Vec<String> = match args.get("extensions") {
        Some(Value::Array(list)) => list.iter().filter_map(Value::as_str).map(str::to_string).collect(),
        Some(Value::String(one)) => vec![one.clone()],
        _ => Vec::new(),
    };
    for ext in &mut wanted {
        *ext = ext.trim().trim_start_matches(['*', '.']).to_lowercase();
        if !FOLDER_EXTS.contains(&ext.as_str()) {
            return Err(format!("Этот тип файлов не поддерживается: {ext:?}"));
        }
    }
    if wanted.is_empty() {
        wanted.push("txt".to_string());
    }
    let mut files: Vec<PathBuf> = fs::read_dir(root)
        .map_err(|e| format!("Не удалось прочитать папку: {e}"))?
        .flatten()
        .filter(|e| e.file_type().is_ok_and(|t| t.is_file()))
        .map(|e| e.path())
        .filter(|p| !file_name(p).starts_with('.') && wanted.contains(&extension(p)))
        .collect();
    files.sort_by_key(|p| file_name(p).to_lowercase());
    if files.is_empty() {
        let list = wanted.join(", .");
        return Err(format!("В папке {} нет файлов .{list}", root.display()));
    }
    if files.len() > MAX_FILES {
        return Err(format!("Слишком много файлов: {} (максимум {MAX_FILES}).", files.len()));
    }
    Ok(files)
}

fn preview(lines: &[String]) -> String {
    let mut text = lines.iter().take(PREVIEW).cloned().collect::<Vec<_>>().join("\n");
    if lines.len() > PREVIEW {
        text.push_str(&format!("\n… и ещё {}", lines.len() - PREVIEW));
    }
    text
}

fn decode(bytes: &[u8]) -> Option<String> {
    let utf16 = |read: fn([u8; 2]) -> u16| {
        let units: Vec<u16> = bytes[2..].chunks_exact(2).map(|c| read([c[0], c[1]])).collect();
        String::from_utf16(&units).ok()
    };
    match bytes {
        [0xEF, 0xBB, 0xBF, rest @ ..] => String::from_utf8(rest.to_vec()).ok(),
        [0xFF, 0xFE, ..] => utf16(u16::from_le_bytes),
        [0xFE, 0xFF, ..] => utf16(u16::from_be_bytes),
        _ => String::from_utf8(bytes.to_vec()).ok(),
    }
}

// ─── Сортировка по содержимому ──────────────────────────────────────────────

/// Содержимое файла как имя папки или причина, почему оно не подходит.
fn folder_label(path: &Path) -> Result<String, String> {
    let size = fs::metadata(path).map_err(|e| e.to_string())?.len();
    if size > MAX_LABEL_BYTES {
        return Err("слишком длинное содержимое".into());
    }
    let bytes = fs::read(path).map_err(|e| e.to_string())?;
    let text = decode(&bytes).ok_or("не удалось прочитать как текст")?;
    label_from_text(&text)
}

fn label_from_text(text: &str) -> Result<String, String> {
    let label = text.trim();
    if label.is_empty() {
        return Err("файл пустой".into());
    }
    if label.contains(['\n', '\r']) {
        return Err("внутри несколько строк".into());
    }
    if label.chars().count() > MAX_LABEL_CHARS {
        return Err("слишком длинное содержимое".into());
    }
    let stem = label.split('.').next().unwrap_or("").trim().to_uppercase();
    let reserved = matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || (stem.len() == 4
            && (stem.starts_with("COM") || stem.starts_with("LPT"))
            && stem.ends_with(|c: char| ('1'..='9').contains(&c)));
    let forbidden = |c: char| c.is_control() || "<>:\"/\\|?*".contains(c);
    if reserved || label.ends_with('.') || label.chars().any(forbidden) {
        return Err("такое имя папки Windows не допускает".into());
    }
    Ok(label.to_string())
}

fn prepare_sort(args: &Value, cfg: &Value) -> Result<ToolResult, String> {
    let root = folder_arg(args, cfg)?;
    let mut plan = Vec::new();
    let mut lines = Vec::new();
    let mut skipped = Vec::new();
    let mut groups: BTreeMap<String, usize> = BTreeMap::new();
    for source in text_files(&root, args)? {
        let target = folder_label(&source).and_then(|label| {
            let folder = checked(&root.join(&label).to_string_lossy(), cfg)?;
            let destination = folder.join(file_name(&source));
            if folder.parent() != Some(root.as_path()) || (folder.exists() && !folder.is_dir()) {
                Err(format!("имя «{label}» уже занято"))
            } else if destination.exists() {
                Err(format!("в папке «{label}» уже есть такой файл"))
            } else {
                Ok((label, destination))
            }
        });
        match target {
            Ok((label, destination)) => {
                lines.push(format!("{} → {label}\\", file_name(&source)));
                *groups.entry(label.to_lowercase()).or_default() += 1;
                plan.push(json!({
                    "src": source.to_string_lossy(),
                    "dst": destination.to_string_lossy(),
                    "label": label,
                }));
            }
            Err(reason) => skipped.push(format!("{}: {reason}", file_name(&source))),
        }
    }
    if plan.is_empty() {
        return Err(format!(
            "Ни один файл нельзя разложить по содержимому, ничего не изменено:\n{}",
            preview(&skipped)
        ));
    }
    let mut message = format!(
        "Разложить по содержимому: файлов {}, папок {}?\n{}\n\n{}",
        plan.len(),
        groups.len(),
        root.display(),
        preview(&lines)
    );
    let repeated = groups.values().filter(|count| **count > 1).count();
    if repeated > 0 {
        message.push_str(&format!(
            "\n\nВнимание: у некоторых файлов одинаковое содержимое, они попадут в общую папку (таких папок: {repeated})."
        ));
    }
    if !skipped.is_empty() {
        message.push_str(&format!("\n\nОстанутся на месте ({}):\n{}", skipped.len(), preview(&skipped)));
    }
    Ok(ToolResult::confirm(
        json!({"root": root.to_string_lossy(), "actions": plan, "skipped": skipped}),
        message,
    ))
}

fn execute_sort(data: &Value, cfg: &Value) -> Result<Value, String> {
    let root = checked(data["root"].as_str().unwrap_or(""), cfg)?;
    let mut moved: Vec<(PathBuf, PathBuf, String)> = Vec::new();
    let mut created: Vec<PathBuf> = Vec::new();

    let result: Result<(), String> = (|| {
        for action in data["actions"].as_array().ok_or("Пустой план")? {
            let source = checked(action["src"].as_str().unwrap_or(""), cfg)?;
            let destination = checked(action["dst"].as_str().unwrap_or(""), cfg)?;
            let label = action["label"].as_str().unwrap_or("").to_string();
            let folder = destination.parent().ok_or("Некорректный путь")?.to_path_buf();
            // Пока вы читали подтверждение, файлы могли измениться.
            if source.parent() != Some(root.as_path())
                || folder.parent() != Some(root.as_path())
                || folder_label(&source).ok().as_deref() != Some(label.as_str())
                || destination.exists()
            {
                return Err(format!("{} изменился после подтверждения", file_name(&source)));
            }
            if !folder.exists() {
                fs::create_dir(&folder).map_err(|e| format!("{}: {e}", folder.display()))?;
                created.push(folder);
            }
            fs::rename(&source, &destination).map_err(|e| format!("{}: {e}", file_name(&source)))?;
            moved.push((source, destination, label));
        }
        Ok(())
    })();

    if let Err(error) = result {
        let mut stuck = Vec::new();
        for (source, destination, _) in moved.iter().rev() {
            if source.exists() || fs::rename(destination, source).is_err() {
                stuck.push(destination.display().to_string());
            }
        }
        for folder in created.iter().rev() {
            let _ = fs::remove_dir(folder); // удалит только пустую папку
        }
        let outcome = if stuck.is_empty() {
            "Все файлы возвращены на место.".to_string()
        } else {
            format!("Не удалось вернуть на место: {}", preview(&stuck))
        };
        return Err(format!("Сортировка остановлена: {error}. {outcome}"));
    }

    // Сверяем результат с диском, а не с планом.
    let folders: HashSet<String> = moved
        .iter()
        .filter_map(|(_, d, _)| d.parent())
        .map(|p| p.to_string_lossy().to_lowercase())
        .collect();
    let matching = moved
        .iter()
        .filter(|(source, destination, _)| {
            !source.exists()
                && folder_label(destination)
                    .is_ok_and(|label| label.to_lowercase() == parent_name(destination).to_lowercase())
        })
        .count();
    let mut note = format!(
        "Папок: {}, файлов в них: {}. Имя папки совпало с содержимым: {matching} из {}.",
        folders.len(),
        moved.iter().filter(|(_, d, _)| d.is_file()).count(),
        moved.len()
    );
    let skipped: Vec<String> = data["skipped"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect();
    if !skipped.is_empty() {
        note.push_str(&format!("\nОсталось на месте: {}.\n{}", skipped.len(), preview(&skipped)));
    }
    let moves: Vec<Value> = moved
        .iter()
        .map(|(s, d, _)| json!([s.to_string_lossy(), d.to_string_lossy()]))
        .collect();
    let new_folders: Vec<String> = created.iter().map(|p| p.to_string_lossy().into_owned()).collect();
    Ok(json!({
        "ok": matching == moved.len(),
        "data": format!("Файлы разложены по содержимому. {note}"),
        "effects": {"moved": moves, "folders": new_folders, "notes": [note]},
    }))
}

// ─── Запись в файлы ─────────────────────────────────────────────────────────

fn hash(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// Описание записи одного файла. `old` — хеш прежнего содержимого, null для нового файла.
fn write_item(path: &Path, content: &str, replace: bool) -> Result<Value, String> {
    let mut old = Value::Null;
    if replace {
        if !path.is_file() {
            return Err(format!("Не файл: {}", path.display()));
        }
        if !EDITABLE_EXTS.contains(&extension(path).as_str()) {
            return Err(format!("Этот тип файла нельзя изменить как текст: {}", path.display()));
        }
        let size = fs::metadata(path).map_err(|e| e.to_string())?.len();
        if size > MAX_REPLACE_BYTES {
            return Err(format!("Файл больше 1 МБ, не заменяю: {}", path.display()));
        }
        let bytes = fs::read(path).map_err(|e| format!("{}: {e}", path.display()))?;
        old = json!(hash(&bytes));
    }
    Ok(json!({"path": path.to_string_lossy(), "content": content, "old": old}))
}

fn prepare_write(args: &Value, cfg: &Value) -> Result<ToolResult, String> {
    let overwrite = args.get("overwrite").and_then(Value::as_bool).unwrap_or(false);
    let files = args
        .get("files")
        .and_then(Value::as_array)
        .filter(|f| !f.is_empty())
        .ok_or("Передайте список files: [{\"path\": …, \"content\": …}]")?;
    if files.len() > MAX_FILES {
        return Err(format!("Слишком много файлов: {} (максимум {MAX_FILES}).", files.len()));
    }
    let mut items = Vec::new();
    let mut lines = Vec::new();
    let mut existing = Vec::new();
    let mut seen = HashSet::new();
    let mut total = 0;
    for file in files {
        let raw = file.get("path").and_then(Value::as_str).unwrap_or("");
        if raw.trim().is_empty() {
            return Err("У каждого файла должен быть path.".into());
        }
        let content = match file.get("content") {
            Some(Value::String(text)) => text.clone(),
            Some(Value::Number(number)) => number.to_string(),
            _ => return Err(format!("Нет содержимого (content) для {raw}")),
        };
        total += content.chars().count();
        if total > MAX_TOTAL_CHARS {
            return Err(format!("Слишком много текста (больше {MAX_TOTAL_CHARS} символов)."));
        }
        let mut path = checked(raw, cfg)?;
        let replace = path.exists();
        if replace && !overwrite {
            existing.push(file_name(&path));
            continue;
        }
        if !replace {
            path = check_new_path(&path.to_string_lossy(), cfg)?;
        }
        if !seen.insert(path.to_string_lossy().to_lowercase()) {
            return Err(format!("Файл указан дважды: {}", path.display()));
        }
        let short: String = content.replace(['\r', '\n'], " ").chars().take(60).collect();
        let action = if replace { "заменить" } else { "создать" };
        lines.push(format!("{action} {}: {short}", file_name(&path)));
        items.push(write_item(&path, &content, replace)?);
    }
    if !existing.is_empty() {
        return Err(format!(
            "Эти файлы уже есть, ничего не изменено: {}. Если пользователь просил изменить их содержимое, повтори вызов с overwrite=true.",
            preview(&existing)
        ));
    }
    Ok(confirm_write(items, &lines, ""))
}

fn confirm_write(items: Vec<Value>, lines: &[String], title: &str) -> ToolResult {
    let replaced = items.iter().filter(|i| !i["old"].is_null()).count();
    let folder = items
        .first()
        .and_then(|i| Path::new(i["path"].as_str()?).parent())
        .map(|p| p.display().to_string())
        .unwrap_or_default();
    let mut message = if title.is_empty() {
        format!("Записать файлы ({})?", items.len())
    } else {
        title.to_string()
    };
    message.push_str(&format!("\n{folder}\n\n{}", preview(lines)));
    if replaced > 0 {
        message.push_str(&format!(
            "\n\nСодержимое существующих файлов ({replaced}) будет заменено. Прежнее сохранится в резервной копии."
        ));
    }
    ToolResult::confirm(json!({"items": items}), message)
}

fn integer(args: &Value, key: &str) -> Result<i64, String> {
    let value = args.get(key);
    value
        .and_then(Value::as_i64)
        .or_else(|| value.and_then(Value::as_f64).filter(|f| f.fract() == 0.0).map(|f| f as i64))
        .or_else(|| value.and_then(Value::as_str).and_then(|s| s.trim().parse().ok()))
        .ok_or_else(|| format!("Нужно целое число: '{key}'"))
}

fn prepare_random(args: &Value, cfg: &Value) -> Result<ToolResult, String> {
    let root = folder_arg(args, cfg)?;
    let (min, max) = (integer(args, "min")?, integer(args, "max")?);
    let unique = args.get("unique").and_then(Value::as_bool).unwrap_or(true);
    let files = text_files(&root, args)?;
    let numbers = random_numbers(files.len(), min, max, unique)?;
    let mut items = Vec::new();
    let mut lines = Vec::new();
    for (path, number) in files.iter().zip(&numbers) {
        items.push(write_item(path, &number.to_string(), true)?);
        lines.push(format!("{}: {number}", file_name(path)));
    }
    let kind = if unique { "разные случайные числа" } else { "случайные числа" };
    let title = format!("Записать {kind} от {min} до {max} в файлы ({})?", items.len());
    let mut result = confirm_write(items, &lines, &title);
    result.data["range"] = json!([min, max]);
    Ok(result)
}

fn random_numbers(count: usize, min: i64, max: i64, unique: bool) -> Result<Vec<i64>, String> {
    if min > max {
        return Err(format!("Неверный диапазон: от {min} до {max}."));
    }
    let span = (max as i128 - min as i128 + 1) as u128;
    if unique && (count as u128) > span {
        return Err(format!("В диапазоне от {min} до {max} не хватит разных чисел на {count} файлов."));
    }
    let mut random = Random::new();
    if unique && span <= count as u128 * 4 {
        // Узкий диапазон: перемешиваем все числа и берём первые.
        let mut pool: Vec<i64> = (min..=max).collect();
        for i in 0..count {
            let j = i + random.below((pool.len() - i) as u128) as usize;
            pool.swap(i, j);
        }
        pool.truncate(count);
        return Ok(pool);
    }
    let mut used = HashSet::new();
    let mut numbers = Vec::with_capacity(count);
    while numbers.len() < count {
        let number = (min as i128 + random.below(span) as i128) as i64;
        if !unique || used.insert(number) {
            numbers.push(number);
        }
    }
    Ok(numbers)
}

/// SplitMix64 со случайным начальным значением от операционной системы.
struct Random(u64);

impl Random {
    fn new() -> Self {
        let mut seed = RandomState::new().build_hasher();
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
        seed.write_u128(now.as_nanos());
        Random(seed.finish())
    }

    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Равномерно от 0 до limit - 1 (limit не больше 2^64).
    fn below(&mut self, limit: u128) -> u128 {
        let zone = (1u128 << 64) / limit * limit;
        loop {
            let value = self.next() as u128;
            if value < zone {
                return value % limit;
            }
        }
    }
}

fn backup_root(cfg: &Value) -> PathBuf {
    cfg.get("backup_dir")
        .and_then(Value::as_str)
        .map(PathBuf::from)
        .unwrap_or_else(|| config::data_dir().join("backups"))
}

/// Сохранить прежние версии файлов и список исходных путей.
fn save_backup(old: &[(PathBuf, Vec<u8>)], cfg: &Value) -> Result<PathBuf, String> {
    let root = backup_root(cfg);
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or_default();
    let folder = root.join(format!("{stamp}-{}", std::process::id()));
    let save = || -> std::io::Result<()> {
        fs::create_dir_all(&folder)?;
        let mut index = Vec::new();
        for (i, (path, bytes)) in old.iter().enumerate() {
            let name = format!("{:03}_{}", i + 1, file_name(path));
            fs::write(folder.join(&name), bytes)?;
            index.push(json!({"backup": name, "original": path.to_string_lossy()}));
        }
        fs::write(folder.join("_index.json"), serde_json::to_string_pretty(&index)?)
    };
    save().map_err(|e| format!("Не удалось сделать резервную копию, ничего не изменено: {e}"))?;
    prune_backups(&root);
    Ok(folder)
}

/// Оставляем последние копии. Удаляем только папки с нашим форматом имени и списком внутри.
fn prune_backups(root: &Path) {
    let Ok(entries) = fs::read_dir(root) else { return };
    let mut folders: Vec<(u128, PathBuf)> = entries
        .flatten()
        .filter(|e| e.file_type().is_ok_and(|t| t.is_dir()))
        .filter_map(|e| {
            let name = e.file_name().to_string_lossy().into_owned();
            let (stamp, pid) = name.split_once('-')?;
            pid.parse::<u32>().ok()?;
            Some((stamp.parse().ok()?, e.path()))
        })
        .filter(|(_, p)| p.join("_index.json").is_file())
        .collect();
    folders.sort();
    let extra = folders.len().saturating_sub(KEEP_BACKUPS);
    for (_, folder) in folders.into_iter().take(extra) {
        let _ = fs::remove_dir_all(folder);
    }
}

fn write_new(path: &Path, content: &str) -> std::io::Result<()> {
    let mut file = fs::OpenOptions::new().write(true).create_new(true).open(path)?;
    file.write_all(content.as_bytes())
}

fn execute_write(data: &Value, cfg: &Value) -> Result<Value, String> {
    let items = data["items"].as_array().ok_or("Пустой план")?;

    // 1. Всё проверяем до первой записи.
    let mut plan: Vec<(PathBuf, &str, bool)> = Vec::new();
    let mut old: Vec<(PathBuf, Vec<u8>)> = Vec::new();
    for item in items {
        let path = checked(item["path"].as_str().unwrap_or(""), cfg)?;
        let content = item["content"].as_str().unwrap_or("");
        let replace = !item["old"].is_null();
        if replace {
            let bytes = fs::read(&path).map_err(|e| format!("{}: {e}", path.display()))?;
            if item["old"].as_str() != Some(hash(&bytes).as_str()) {
                return Err(format!(
                    "{} изменился после подтверждения, ничего не записано.",
                    file_name(&path)
                ));
            }
            old.push((path.clone(), bytes));
        } else if path.exists() {
            return Err(format!("{} уже существует, ничего не записано.", path.display()));
        }
        plan.push((path, content, replace));
    }
    let backup = if old.is_empty() { None } else { Some(save_backup(&old, cfg)?) };

    // 2. Пишем; при ошибке возвращаем всё, что успели изменить.
    let mut touched: Vec<(&Path, bool)> = Vec::new();
    let mut failure = None;
    for (path, content, replace) in &plan {
        let result = if *replace {
            // Ошибка посреди записи тоже портит файл, поэтому отмечаем его заранее.
            touched.push((path.as_path(), true));
            fs::write(path, content)
        } else {
            path.parent()
                .map_or(Ok(()), fs::create_dir_all)
                .and_then(|_| write_new(path, content))
                .inspect(|_| touched.push((path.as_path(), false)))
        };
        if let Err(e) = result {
            failure = Some(format!("{}: {e}", file_name(path)));
            break;
        }
    }
    if let Some(error) = failure {
        let mut stuck = Vec::new();
        for (path, replaced) in touched.iter().rev() {
            let restored = if *replaced {
                old.iter()
                    .find(|(p, _)| p.as_path() == *path)
                    .is_some_and(|(_, bytes)| fs::write(path, bytes).is_ok())
            } else {
                fs::remove_file(path).is_ok()
            };
            if !restored {
                stuck.push(path.display().to_string());
            }
        }
        let outcome = if stuck.is_empty() {
            "Изменения отменены.".to_string()
        } else {
            let place = backup.map(|b| format!(" Копия: {}", b.display())).unwrap_or_default();
            format!("Не удалось вернуть: {}.{place}", preview(&stuck))
        };
        return Err(format!("Запись остановлена: {error}. {outcome}"));
    }

    // 3. Сверяем с диском.
    let written: Vec<String> = plan
        .iter()
        .filter_map(|(path, content, _)| {
            let text = fs::read_to_string(path).ok()?;
            (text == *content).then_some(text)
        })
        .collect();
    let mut note = format!("Записано правильно файлов: {} из {}.", written.len(), plan.len());
    if let Some((min, max)) = data["range"].get(0).zip(data["range"].get(1)) {
        let (min, max) = (min.as_i64().unwrap_or(0), max.as_i64().unwrap_or(0));
        let numbers: Vec<i64> = written
            .iter()
            .filter_map(|t| t.parse().ok())
            .filter(|n| (min..=max).contains(n))
            .collect();
        let different = numbers.iter().collect::<HashSet<_>>().len();
        note.push_str(&format!(
            " Чисел от {min} до {max}: {}, разных: {different}.",
            numbers.len()
        ));
    }
    if let Some(folder) = &backup {
        note.push_str(&format!(" Прежнее содержимое сохранено: {}", folder.display()));
    }
    let paths = |replaced: bool| -> Vec<String> {
        plan.iter()
            .filter(|(_, _, r)| *r == replaced)
            .map(|(p, _, _)| p.to_string_lossy().into_owned())
            .collect()
    };
    Ok(json!({
        "ok": written.len() == plan.len(),
        "data": note,
        "effects": {"files": paths(false), "changed": paths(true), "notes": [note]},
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Temp(PathBuf);

    impl Temp {
        fn new(name: &str) -> Self {
            let unique = Random::new().next();
            let path = std::env::temp_dir().join(format!("ctxai {name} {unique:x}"));
            fs::create_dir_all(path.join("data")).unwrap();
            Temp(crate::tools::resolve_path(&path.to_string_lossy()))
        }
        fn data(&self) -> PathBuf {
            self.0.join("data")
        }
        fn put(&self, name: &str, content: &str) -> PathBuf {
            let path = self.data().join(name);
            fs::write(&path, content).unwrap();
            path
        }
        fn cfg(&self) -> Value {
            json!({
                "tools_modify_enabled": true,
                "active_context_paths": [self.data().to_string_lossy()],
                "backup_dir": self.0.join("backups").to_string_lossy(),
            })
        }
        fn run(&self, name: &str, args: Value) -> (Value, String) {
            let plan = prepare(name, &args, &self.cfg());
            if !plan.needs_confirm {
                return (plan.to_json(), String::new());
            }
            (execute(name, &plan.data, &self.cfg()), plan.confirm_message)
        }
        fn text(&self, name: &str) -> String {
            fs::read_to_string(self.data().join(name)).unwrap()
        }
    }

    impl Drop for Temp {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn full_scenario_gives_matching_folders() {
        let t = Temp::new("сценарий");
        for i in 1..=10 {
            t.put(&format!("file{i}.txt"), "старый текст");
        }
        t.put("README.md", "не трогать");
        let dir = t.data().to_string_lossy().into_owned();
        let (r, message) = t.run("fill_random_numbers", json!({"path": dir, "min": 1, "max": "2048"}));
        assert_eq!(r["ok"], true, "{r}");
        assert!(message.contains("(10)") && message.contains("резервной копии"));
        assert_eq!(t.text("README.md"), "не трогать");
        let (r, _) = t.run("sort_files_by_content", json!({"path": dir}));
        assert_eq!(r["ok"], true, "{r}");
        assert!(r["data"].as_str().unwrap().contains("10 из 10"));
        let folders: Vec<PathBuf> = fs::read_dir(t.data())
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect();
        assert_eq!(folders.len(), 10);
        for folder in folders {
            let files: Vec<PathBuf> = fs::read_dir(&folder).unwrap().flatten().map(|e| e.path()).collect();
            assert_eq!(files.len(), 1);
            assert_eq!(fs::read_to_string(&files[0]).unwrap(), file_name(&folder));
            assert!((1..=2048).contains(&file_name(&folder).parse::<i32>().unwrap()));
        }
    }

    #[test]
    fn problems_are_shown_before_moving() {
        let t = Temp::new("проблемы");
        t.put("a.txt", "\u{feff}5\r\n");
        t.put("b.txt", "5");
        t.put("empty.txt", "  ");
        t.put("lines.txt", "1\n2");
        t.put("bad.txt", "..\\..\\x");
        t.put("con.txt", "CON");
        let (r, message) = t.run("sort_files_by_content", json!({"path": t.data().to_string_lossy()}));
        assert_eq!(r["ok"], true, "{r}");
        assert!(message.contains("файлов 2, папок 1") && message.contains("одинаковое содержимое"));
        assert!(message.contains("Останутся на месте (4)") && message.contains("empty.txt: файл пустой"));
        assert!(t.data().join("5").join("a.txt").exists() && t.data().join("5").join("b.txt").exists());
        assert!(t.data().join("bad.txt").exists() && t.data().join("con.txt").exists());
    }

    #[test]
    fn changed_file_stops_and_rolls_back_the_sort() {
        let t = Temp::new("откат");
        t.put("a.txt", "1");
        t.put("b.txt", "2");
        let plan = prepare("sort_files_by_content", &json!({"path": t.data().to_string_lossy()}), &t.cfg());
        t.put("b.txt", "3");
        let r = execute("sort_files_by_content", &plan.data, &t.cfg());
        assert_eq!(r["ok"], false);
        assert!(t.data().join("a.txt").exists() && t.data().join("b.txt").exists());
        assert!(!t.data().join("1").exists() && !t.data().join("3").exists());
    }

    #[test]
    fn writing_needs_explicit_overwrite_and_keeps_a_backup() {
        let t = Temp::new("запись");
        t.put("a.txt", "старое");
        let files = json!([{"path": "a.txt", "content": 7}, {"path": "новый.txt", "content": "x"}]);
        let (r, _) = t.run("write_text_files", json!({"files": files}));
        assert_eq!(r["ok"], false);
        assert!(r["data"].as_str().unwrap().contains("overwrite=true"));
        assert!(t.text("a.txt") == "старое" && !t.data().join("новый.txt").exists());

        let (r, _) = t.run("write_text_files", json!({"files": files, "overwrite": true}));
        assert_eq!(r["ok"], true, "{r}");
        assert!(t.text("a.txt") == "7" && t.text("новый.txt") == "x");
        assert_eq!(r["effects"]["files"].as_array().unwrap().len(), 1);
        assert_eq!(r["effects"]["changed"].as_array().unwrap().len(), 1);
        let copy = fs::read_dir(t.0.join("backups")).unwrap().flatten().next().unwrap().path();
        assert_eq!(fs::read_to_string(copy.join("001_a.txt")).unwrap(), "старое");
        assert!(fs::read_to_string(copy.join("_index.json")).unwrap().contains("a.txt"));
    }

    #[test]
    fn failed_write_restores_everything() {
        let t = Temp::new("сбой");
        let a = t.put("a.txt", "старое");
        let locked = t.put("z.txt", "только чтение");
        let files = json!([{"path": a, "content": "1"}, {"path": "new.txt", "content": "2"},
                           {"path": locked, "content": "3"}]);
        let plan = prepare("write_text_files", &json!({"files": files, "overwrite": true}), &t.cfg());
        assert!(plan.needs_confirm, "{}", plan.data);
        let mut rights = fs::metadata(&locked).unwrap().permissions();
        rights.set_readonly(true);
        fs::set_permissions(&locked, rights.clone()).unwrap();
        let r = execute("write_text_files", &plan.data, &t.cfg());
        #[allow(clippy::permissions_set_readonly_false)]
        rights.set_readonly(false);
        fs::set_permissions(&locked, rights).unwrap();
        assert_eq!(r["ok"], false, "{r}");
        assert!(t.text("a.txt") == "старое" && t.text("z.txt") == "только чтение");
        assert!(!t.data().join("new.txt").exists());
    }

    #[test]
    fn edits_made_after_confirmation_are_not_lost() {
        let t = Temp::new("правка");
        t.put("a.txt", "1");
        let args = json!({"path": t.data().to_string_lossy(), "min": 1, "max": 9});
        let plan = prepare("fill_random_numbers", &args, &t.cfg());
        t.put("a.txt", "важная правка");
        assert_eq!(execute("fill_random_numbers", &plan.data, &t.cfg())["ok"], false);
        assert_eq!(t.text("a.txt"), "важная правка");
    }

    #[test]
    fn unsafe_requests_are_refused() {
        let t = Temp::new("защита");
        let program = t.put("tool.exe", "MZ");
        t.put("a.txt", "1");
        let outside = t.0.join("outside.txt");
        for path in [&program, &outside] {
            let args = json!({"files": [{"path": path, "content": "x"}], "overwrite": true});
            assert_eq!(t.run("write_text_files", args).0["ok"], false);
        }
        assert!(!outside.exists());
        let mut off = t.cfg();
        off["tools_modify_enabled"] = json!(false);
        for name in TOOLS {
            let args = json!({"path": t.data().to_string_lossy(), "min": 1, "max": 2, "files": [{"path": "b.txt", "content": ""}]});
            assert!(!prepare(name, &args, &off).ok, "{name}");
        }
    }

    #[test]
    fn random_numbers_respect_the_rules() {
        for _ in 0..200 {
            let numbers = random_numbers(10, 1, 2048, true).unwrap();
            assert_eq!(numbers.iter().collect::<HashSet<_>>().len(), 10);
            assert!(numbers.iter().all(|n| (1..=2048).contains(n)));
        }
        let mut all = random_numbers(10, -4, 5, true).unwrap();
        all.sort();
        assert_eq!(all, (-4..=5).collect::<Vec<_>>());
        assert!(random_numbers(3, 1, 2, true).is_err());
        assert!(random_numbers(1, 5, 1, true).is_err());
        assert_eq!(random_numbers(5, 7, 7, false).unwrap(), vec![7; 5]);
        assert_eq!(random_numbers(3, i64::MIN, i64::MAX, true).unwrap().len(), 3);
    }
}
