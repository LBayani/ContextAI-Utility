//! Подменю ContextAI в главном меню ПКМ Windows 11.
//!
//! Само меню рисует DLL из `shell_ext/` (пакет ставит `win11_menu/win11_menu.ps1`).
//! Здесь программа публикует для неё список команд и запускает установщик.

use crate::config;
use crate::context_menu::{self, MenuAction};
use serde_json::{json, Value};
use std::env;
use std::fs;
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use winreg::enums::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE};
use winreg::RegKey;

const CREATE_NO_WINDOW: u32 = 0x08000000;
/// Совпадает с Identity Name в win11_menu/AppxManifest.xml.
const PACKAGE_PREFIX: &str = "ContextAI.ExplorerMenu_";
/// Больше 16 команд в подменю Windows 11 не показывает.
const MAX_ACTIONS: usize = 16;

static BUSY: AtomicBool = AtomicBool::new(false);

fn kit_dir() -> PathBuf {
    config::app_dir().join("win11_menu")
}

fn script() -> PathBuf {
    kit_dir().join("win11_menu.ps1")
}

/// Команды для подменю; «Открыть в ContextAI…» (последняя) остаётся всегда.
fn limit_actions(mut actions: Vec<MenuAction>) -> Vec<MenuAction> {
    if actions.len() > MAX_ACTIONS {
        if let Some(ask) = actions.pop() {
            actions.truncate(MAX_ACTIONS - 1);
            actions.push(ask);
        }
    }
    actions
}

/// Какую копию открывать из меню. Сборка debug не прописывает себя, если рядом
/// есть release: иначе меню продолжит запускать её, даже когда она устареет.
fn menu_exe() -> Result<PathBuf, String> {
    let exe = env::current_exe().map_err(|e| e.to_string())?;
    if cfg!(debug_assertions) {
        if let (Some(target), Some(name)) = (exe.parent().and_then(|p| p.parent()), exe.file_name()) {
            let release = target.join("release").join(name);
            if release.is_file() {
                return Ok(release);
            }
        }
    }
    Ok(exe)
}

/// Записать menu.json для DLL. Она читает его при каждом открытии меню,
/// поэтому новые команды появляются без переустановки.
pub fn write_menu(quick_commands: Option<&[Value]>) -> Result<(), String> {
    let exe = menu_exe()?;
    let actions: Vec<Value> = limit_actions(context_menu::menu_actions(quick_commands))
        .iter()
        .map(|a| json!({"id": a.id, "name": a.name}))
        .collect();
    let data = json!({
        "exe": exe.to_string_lossy(),
        "icon": context_menu::fast_icon_path(),
        "actions": actions,
    });
    let dir = config::ipc_dir().join("shell");
    fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let tmp = dir.join(format!("menu.{}.tmp", std::process::id()));
    fs::write(&tmp, data.to_string()).map_err(|e| e.to_string())?;
    fs::rename(&tmp, dir.join("menu.json")).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        e.to_string()
    })
}

fn is_windows_11() -> bool {
    RegKey::predef(HKEY_LOCAL_MACHINE)
        .open_subkey(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion")
        .and_then(|k| k.get_value::<String, _>("CurrentBuildNumber"))
        .ok()
        .and_then(|b| b.parse::<u32>().ok())
        .is_some_and(|build| build >= 22000)
}

fn is_installed() -> bool {
    RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(
            r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages",
        )
        .map(|k| {
            k.enum_keys()
                .flatten()
                .any(|name| name.starts_with(PACKAGE_PREFIX))
        })
        .unwrap_or(false)
}

pub fn status() -> Value {
    json!({
        "supported": is_windows_11(),
        "installed": is_installed(),
        "available": script().is_file() && kit_dir().join("contextai_shell.dll").is_file(),
        "busy": BUSY.load(Ordering::SeqCst),
    })
}

/// Запустить установщик. Запрос администратора показывает сам скрипт и
/// только для добавления/удаления сертификата. Блокирует поток до завершения.
pub fn run(install: bool) -> Result<String, String> {
    if BUSY.swap(true, Ordering::SeqCst) {
        return Err("Установка уже выполняется".to_string());
    }
    let result = run_script(install);
    BUSY.store(false, Ordering::SeqCst);
    result
}

fn run_script(install: bool) -> Result<String, String> {
    let script = script();
    if !script.is_file() {
        return Err(format!("Не найден файл установки: {}", script.display()));
    }
    let exe = menu_exe()?;
    let system = env::var_os("SystemRoot")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(r"C:\Windows"));
    // Windows PowerShell 5.1: в нём есть модули Appx и PKI.
    let output = Command::new(system.join(r"System32\WindowsPowerShell\v1.0\powershell.exe"))
        .args(["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"])
        .arg(&script)
        .args(["-Action", if install { "Install" } else { "Uninstall" }])
        .arg("-Exe")
        .arg(&exe)
        // Запуск из PowerShell 7 подменяет путь к модулям — 5.1 их не загрузит.
        .env_remove("PSModulePath")
        .creation_flags(CREATE_NO_WINDOW)
        .stdin(Stdio::null())
        .output()
        .map_err(|e| format!("Не удалось запустить PowerShell: {e}"))?;
    let text = String::from_utf8_lossy(&output.stdout);
    let last = text
        .lines()
        .rev()
        .map(str::trim)
        .find(|l| !l.is_empty())
        .unwrap_or("Установщик не вернул результат")
        .to_string();
    if output.status.success() {
        Ok(last)
    } else {
        Err(last)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn open_command_survives_the_limit() {
        let make = |n: usize| -> Vec<MenuAction> {
            (0..n)
                .map(|i| MenuAction { id: format!("cmd{i}"), name: format!("Команда {i}") })
                .chain([MenuAction { id: "ask".into(), name: "Открыть".into() }])
                .collect()
        };
        assert_eq!(limit_actions(make(3)).len(), 4);
        let limited = limit_actions(make(30));
        assert_eq!(limited.len(), MAX_ACTIONS);
        assert_eq!(limited.last().unwrap().id, "ask");
        assert_eq!(limited[14].id, "cmd14");
    }
}
