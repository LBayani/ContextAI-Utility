//! Список команд меню (menu.json) и сборка командной строки ContextAI.

use serde_json::Value;
use std::path::{Path, PathBuf};

/// Windows 11 показывает в подменю не больше 16 команд.
pub const MAX_ACTIONS: usize = 16;
/// Предел CreateProcessW — 32 767 символов UTF-16; оставляем запас.
pub const MAX_COMMAND_LINE: usize = 30_000;
const MAX_MENU_FILE: u64 = 256 * 1024;

#[derive(Debug, Clone, PartialEq)]
pub struct Action {
    pub id: String,
    pub name: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Menu {
    pub exe: PathBuf,
    pub icon: Option<PathBuf>,
    pub actions: Vec<Action>,
}

/// Разбор menu.json. None — меню не показываем.
pub fn parse(text: &str) -> Option<Menu> {
    let data: Value = serde_json::from_str(text).ok()?;
    let exe = PathBuf::from(data.get("exe")?.as_str()?);
    let is_exe = exe
        .extension()
        .is_some_and(|e| e.eq_ignore_ascii_case("exe"));
    if !exe.is_absolute() || !is_exe {
        return None;
    }
    let icon = data
        .get("icon")
        .and_then(Value::as_str)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute());
    let actions: Vec<Action> = data
        .get("actions")?
        .as_array()?
        .iter()
        .filter_map(|a| {
            let id = a.get("id")?.as_str()?;
            let name = a.get("name")?.as_str()?.trim();
            // id попадает в командную строку — только безопасные символы.
            let safe = !id.is_empty()
                && !id.starts_with('-')
                && id.chars().all(|c| c.is_alphanumeric() || c == '-' || c == '_');
            (safe && !name.is_empty()).then(|| Action {
                id: id.to_string(),
                name: name.to_string(),
            })
        })
        .take(MAX_ACTIONS)
        .collect();
    (!actions.is_empty()).then_some(Menu { exe, icon, actions })
}

pub fn load(path: &Path) -> Option<Menu> {
    if std::fs::metadata(path).ok()?.len() > MAX_MENU_FILE {
        return None;
    }
    let text = std::fs::read_to_string(path).ok()?;
    parse(text.trim_start_matches('\u{feff}')).filter(|m| m.exe.is_file())
}

/// Экранирование аргумента по правилам CommandLineToArgvW. Корень диска `I:\`
/// превращается в `"I:\\"`: иначе `\"` съедает закрывающую кавычку.
pub fn quote(arg: &str) -> String {
    let mut out = String::with_capacity(arg.len() + 2);
    out.push('"');
    let mut slashes = 0;
    for c in arg.chars() {
        match c {
            '\\' => slashes += 1,
            '"' => {
                out.push_str(&"\\".repeat(slashes * 2 + 1));
                out.push('"');
                slashes = 0;
            }
            _ => {
                out.push_str(&"\\".repeat(slashes));
                out.push(c);
                slashes = 0;
            }
        }
    }
    out.push_str(&"\\".repeat(slashes * 2));
    out.push('"');
    out
}

fn utf16_len(s: &str) -> usize {
    s.encode_utf16().count()
}

/// Параметры запуска (без имени exe). Обычно одна строка; если выбрано
/// столько файлов, что строка не помещается, — несколько: ContextAI
/// объединяет запросы, пришедшие подряд.
pub fn parameter_lines(exe: &Path, action: &str, paths: &[String]) -> Vec<String> {
    let prefix = if action == "ask" {
        String::new()
    } else {
        format!("--run {action}")
    };
    let budget = MAX_COMMAND_LINE.saturating_sub(utf16_len(&exe.to_string_lossy()) + 3);
    let mut lines = Vec::new();
    let mut line = prefix.clone();
    let mut used = utf16_len(&line);
    let mut has_path = false;
    for path in paths {
        let arg = quote(path);
        let cost = utf16_len(&arg) + 1;
        if has_path && used + cost > budget {
            lines.push(std::mem::replace(&mut line, prefix.clone()));
            used = utf16_len(&line);
        }
        if !line.is_empty() {
            line.push(' ');
        }
        line.push_str(&arg);
        used += cost;
        has_path = true;
    }
    lines.push(line);
    lines
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::core::{HSTRING, PCWSTR};
    use windows::Win32::UI::Shell::CommandLineToArgvW;

    fn argv(line: &str) -> Vec<String> {
        let wide = HSTRING::from(line);
        unsafe {
            let mut count = 0;
            let args = CommandLineToArgvW(PCWSTR(wide.as_ptr()), &mut count);
            (0..count as usize)
                .map(|i| (*args.add(i)).to_string().unwrap())
                .collect()
        }
    }

    #[test]
    fn quoting_survives_real_windows_parsing() {
        for path in [r"I:\", r"C:\Папка с пробелами\", r"H:\a\b.txt", r"\\srv\share\x y"] {
            let line = format!("\"C:\\x.exe\" {}", quote(path));
            assert_eq!(argv(&line), ["C:\\x.exe", path]);
        }
    }

    #[test]
    fn action_and_paths_go_into_one_line() {
        let paths = vec![r"C:\a 1.txt".to_string(), r"I:\".to_string()];
        let lines = parameter_lines(Path::new(r"C:\x.exe"), "annotate", &paths);
        assert_eq!(lines.len(), 1);
        assert_eq!(
            argv(&format!("x {}", lines[0]))[1..],
            ["--run", "annotate", r"C:\a 1.txt", r"I:\"]
        );
        assert_eq!(parameter_lines(Path::new("x"), "ask", &[]), [""]);
    }

    #[test]
    fn huge_selection_is_split_without_losing_files() {
        let paths: Vec<String> = (0..1000)
            .map(|i| format!(r"H:\Очень длинный путь к папке проекта\материалы\файл номер {i}.mp4"))
            .collect();
        let exe = Path::new(r"C:\ContextAI\ContextAI.exe");
        let lines = parameter_lines(exe, "summary", &paths);
        assert!(lines.len() > 1);
        let mut seen = Vec::new();
        for line in &lines {
            assert!(utf16_len(line) < MAX_COMMAND_LINE);
            let args = argv(&format!("x {line}"));
            assert_eq!(args[1..3], ["--run", "summary"]);
            seen.extend_from_slice(&args[3..]);
        }
        assert_eq!(seen, paths);
    }

    #[test]
    fn unsafe_menu_data_is_rejected() {
        let ok = r#"{"exe":"C:\\x\\ContextAI.exe","icon":"C:\\i.ico","actions":[
            {"id":"annotate","name":"Аннотация"},{"id":"a b","name":"x"},
            {"id":"--tray","name":"x"},{"id":"empty","name":"  "}]}"#;
        let menu = parse(ok).unwrap();
        assert_eq!(menu.actions.len(), 1);
        assert_eq!(menu.actions[0].id, "annotate");
        for bad in [
            "",
            "{}",
            r#"{"exe":"ContextAI.exe","actions":[{"id":"a","name":"b"}]}"#,
            r#"{"exe":"C:\\x.bat","actions":[{"id":"a","name":"b"}]}"#,
            r#"{"exe":"C:\\x.exe","actions":[]}"#,
        ] {
            assert!(parse(bad).is_none(), "{bad}");
        }
    }
}
