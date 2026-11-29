//! Отчёт по факту: что инструменты изменили и осталось ли это на диске.
//!
//! Инструменты возвращают поле `effects`. Модель его не видит, а в конце
//! ответа программа сверяет список с диском и добавляет итог сама.

use crate::tools;
use serde_json::Value;
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

const MAX_MISSING: usize = 5;

#[derive(Default)]
pub struct Report {
    files: BTreeSet<PathBuf>,
    folders: BTreeSet<PathBuf>,
    changed: BTreeSet<PathBuf>,
    moved: BTreeSet<PathBuf>,
    deleted: BTreeSet<PathBuf>,
    notes: Vec<String>,
    failed: usize,
}

fn paths(effects: &Value, key: &str) -> Vec<PathBuf> {
    let list = effects.get(key).and_then(Value::as_array);
    list.into_iter().flatten().filter_map(Value::as_str).map(PathBuf::from).collect()
}

/// Путь после переноса `from` → `to`; вложенные файлы переезжают вместе с папкой.
fn relocate(set: &mut BTreeSet<PathBuf>, from: &Path, to: &Path) -> bool {
    let inside: Vec<PathBuf> = set.iter().filter(|p| p.starts_with(from)).cloned().collect();
    for path in &inside {
        set.remove(path);
        if let Ok(rest) = path.strip_prefix(from) {
            set.insert(if rest.as_os_str().is_empty() { to.to_path_buf() } else { to.join(rest) });
        }
    }
    !inside.is_empty()
}

impl Report {
    /// Учесть результат инструмента и убрать из него служебное поле.
    pub fn add(&mut self, tool: &str, result: &mut Value) {
        let ok = result.get("ok").and_then(Value::as_bool) == Some(true);
        if !ok && tools::MODIFY_TOOLS.contains(&tool) {
            self.failed += 1;
        }
        let Some(effects) = result.as_object_mut().and_then(|r| r.remove("effects")) else {
            return;
        };
        for pair in effects.get("moved").and_then(Value::as_array).into_iter().flatten() {
            let side = |i: usize| pair.get(i).and_then(Value::as_str).map(PathBuf::from);
            if let (Some(from), Some(to)) = (side(0), side(1)) {
                for set in [&mut self.files, &mut self.folders, &mut self.changed, &mut self.moved] {
                    relocate(set, &from, &to);
                }
                self.moved.insert(to);
            }
        }
        for path in paths(&effects, "deleted") {
            for set in [&mut self.files, &mut self.folders, &mut self.changed, &mut self.moved] {
                set.retain(|p| !p.starts_with(&path));
            }
            self.deleted.insert(path);
        }
        self.files.extend(paths(&effects, "files"));
        self.folders.extend(paths(&effects, "folders"));
        self.changed.extend(paths(&effects, "changed"));
        let notes = effects.get("notes").and_then(Value::as_array);
        self.notes.extend(notes.into_iter().flatten().filter_map(Value::as_str).map(str::to_string));
    }

    fn is_empty(&self) -> bool {
        self.files.is_empty()
            && self.folders.is_empty()
            && self.changed.is_empty()
            && self.moved.is_empty()
            && self.deleted.is_empty()
    }

    /// Итог для ответа. `claimed` — модель написала, что выполнила действие.
    pub fn text(&self, claimed: bool) -> Option<String> {
        if self.is_empty() {
            return if self.failed > 0 {
                Some("⚠ **Проверено программой:** на диске ничего не изменилось, действие не выполнено.".into())
            } else if claimed {
                Some("⚠ **Проверено программой:** на диске ничего не изменилось. Модель написала о действии, но не выполнила его.".into())
            } else {
                None
            };
        }
        let mut parts = Vec::new();
        let mut missing: Vec<String> = Vec::new();
        for (label, set) in [
            ("создано файлов", &self.files),
            ("создано папок", &self.folders),
            ("изменено файлов", &self.changed),
            ("перемещено", &self.moved),
        ] {
            if set.is_empty() {
                continue;
            }
            let present = set.iter().filter(|p| p.exists()).count();
            parts.push(if present == set.len() {
                format!("{label}: {present}")
            } else {
                format!("{label}: {present} из {}", set.len())
            });
            missing.extend(set.iter().filter(|p| !p.exists()).map(|p| p.display().to_string()));
        }
        if !self.deleted.is_empty() {
            parts.push(format!("удалено в Корзину: {}", self.deleted.len()));
        }
        let mut text = format!("**Проверено на диске:** {}.", parts.join(", "));
        for note in &self.notes {
            text.push_str(&format!("\n\n{note}"));
        }
        if !missing.is_empty() {
            missing.truncate(MAX_MISSING);
            text.push_str(&format!("\n\n⚠ Не найдено на диске: {}", missing.join("; ")));
        }
        if self.failed > 0 {
            text.push_str(&format!("\n\nНеудачных попыток по ходу работы: {}.", self.failed));
        }
        Some(text)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn report_follows_the_disk_and_not_the_words() {
        let mut report = Report::default();
        assert!(report.text(false).is_none());
        assert!(report.text(true).unwrap().contains("ничего не изменилось"));

        let dir = std::env::temp_dir();
        let gone = dir.join("contextai-такого-файла-нет.txt");
        let mut result = json!({"ok": true, "data": "x",
            "effects": {"folders": [dir], "files": [gone], "notes": ["Папок: 10."]}});
        report.add("write_text_file", &mut result);
        assert!(result.get("effects").is_none());
        let text = report.text(true).unwrap();
        assert!(text.contains("создано папок: 1") && text.contains("создано файлов: 0 из 1"));
        assert!(text.contains("Не найдено") && text.contains("Папок: 10."));
    }

    #[test]
    fn moved_and_deleted_files_are_tracked() {
        let mut report = Report::default();
        report.add("create_folder", &mut json!({"ok": true, "effects": {"folders": ["C:\\a\\b"], "files": ["C:\\a\\b\\1.txt"]}}));
        report.add("move_file", &mut json!({"ok": true, "effects": {"moved": [["C:\\a\\b", "C:\\c"]]}}));
        assert!(report.files.contains(Path::new("C:\\c\\1.txt")) && report.folders.contains(Path::new("C:\\c")));
        report.add("delete_to_recycle_bin", &mut json!({"ok": true, "effects": {"deleted": ["C:\\c"]}}));
        assert!(report.files.is_empty() && report.folders.is_empty() && report.deleted.len() == 1);
    }

    #[test]
    fn failed_action_is_reported() {
        let mut report = Report::default();
        report.add("move_file", &mut json!({"ok": false, "data": "нет"}));
        assert!(report.text(false).unwrap().contains("не выполнено"));
    }
}
