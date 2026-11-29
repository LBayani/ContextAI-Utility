use crate::config;
use serde_json::{json, Value};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use winreg::enums::HKEY_CURRENT_USER;
use winreg::RegKey;

pub const MENU_LABEL: &str = "ContextAI";

pub const TARGETS: &[(&str, &str, &str)] = &[
    (r"Software\Classes\*\shell\ContextAI", "%1", "Файлы (*)"),
    (
        r"Software\Classes\Directory\shell\ContextAI",
        "%1",
        "Папки (Directory)",
    ),
    (
        r"Software\Classes\Directory\Background\shell\ContextAI",
        "%V",
        r"Фон окна Проводника (Directory\Background)",
    ),
];

pub fn icon_path() -> PathBuf {
    let dir = config::app_dir();
    dir.join("ui").join("icon.ico")
}

pub fn get_command_string(param: &str, exe_path: Option<&Path>, run: Option<&str>) -> String {
    let run_part = match run {
        Some(r) if !r.is_empty() => format!("--run {} ", r),
        _ => String::new(),
    };
    let resolved_exe = exe_path
        .map(|p| p.to_path_buf())
        .or_else(|| env::current_exe().ok())
        .unwrap_or_else(|| config::app_dir().join("ContextAI.exe"));

    format!("\"{}\" {}\"{}\"", resolved_exe.display(), run_part, param)
}

pub fn fast_icon_path() -> String {
    let src = icon_path();
    if !src.exists() {
        return String::new();
    }
    let Some(base) = env::var_os("LOCALAPPDATA") else {
        return src.to_string_lossy().to_string();
    };
    let target = PathBuf::from(base).join("ContextAI").join("icon.ico");
    if let Some(parent) = target.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let src_len = fs::metadata(&src).map(|m| m.len()).unwrap_or(0);
    let dst_len = fs::metadata(&target).map(|m| m.len()).unwrap_or(0);
    if !target.exists() || src_len != dst_len {
        let _ = fs::copy(&src, &target);
    }
    if target.exists() {
        target.to_string_lossy().to_string()
    } else {
        src.to_string_lossy().to_string()
    }
}

pub fn notify_shell_changed() {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::UI::Shell::{SHChangeNotify, SHCNE_ASSOCCHANGED, SHCNF_IDLIST};
        SHChangeNotify(SHCNE_ASSOCCHANGED as i32, SHCNF_IDLIST, std::ptr::null(), std::ptr::null());
    }
}

#[derive(Debug, Clone)]
pub struct MenuAction {
    pub id: String,
    pub name: String,
}

pub fn menu_actions(quick_commands: Option<&[Value]>) -> Vec<MenuAction> {
    let loaded;
    let cmds: &[Value] = match quick_commands {
        Some(c) => c,
        None => {
            loaded = config::load();
            loaded
                .get("quick_commands")
                .and_then(|v| v.as_array())
                .map(|v| v.as_slice())
                .unwrap_or(&[])
        }
    };

    let mut actions = Vec::new();
    for cmd in cmds {
        let menu = cmd.get("menu").and_then(|v| v.as_bool()).unwrap_or(false);
        let cmd_id = cmd.get("id").and_then(|v| v.as_str()).unwrap_or("");
        if menu
            && !cmd_id.is_empty()
            && cmd_id
                .chars()
                .all(|ch| ch.is_alphanumeric() || ch == '-' || ch == '_')
        {
            let name = cmd
                .get("name")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .unwrap_or(cmd_id);
            actions.push(MenuAction {
                id: cmd_id.to_string(),
                name: name.to_string(),
            });
        }
    }
    actions.push(MenuAction {
        id: "ask".to_string(),
        name: "Открыть в ContextAI…".to_string(),
    });
    actions
}

fn action_key(index: usize, action_id: &str) -> String {
    format!("{:02}_{}", index, action_id)
}

pub fn install(quick_commands: Option<&[Value]>) -> (bool, Vec<String>) {
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let icon_str = fast_icon_path();
    let actions = menu_actions(quick_commands);
    let mut installed_targets = Vec::new();
    let mut errors = Vec::new();

    for &(key_path, param, desc) in TARGETS {
        let _ = hkcu.delete_subkey_all(key_path);
        match hkcu.create_subkey(key_path) {
            Ok((key, _)) => {
                let _ = key.set_value("MUIVerb", &MENU_LABEL);
                let _ = key.set_value("SubCommands", &"");
                if !icon_str.is_empty() {
                    let _ = key.set_value("Icon", &icon_str);
                }
                let mut sub_ok = true;
                for (idx, action) in actions.iter().enumerate() {
                    let action_path = format!(r"{}\shell\{}", key_path, action_key(idx + 1, &action.id));
                    if let Ok((akey, _)) = hkcu.create_subkey(&action_path) {
                        let _ = akey.set_value("MUIVerb", &action.name);
                        let run = if action.id == "ask" {
                            None
                        } else {
                            Some(action.id.as_str())
                        };
                        let cmd_str = get_command_string(param, None, run);
                        if let Ok((cmd_key, _)) = hkcu.create_subkey(format!(r"{}\command", action_path)) {
                            let _ = cmd_key.set_value("", &cmd_str);
                        } else {
                            sub_ok = false;
                        }
                    } else {
                        sub_ok = false;
                    }
                }
                if sub_ok {
                    installed_targets.push(desc.to_string());
                } else {
                    errors.push(format!("{}: ошибка создания подключей", desc));
                }
            }
            Err(e) => errors.push(format!("{}: {}", desc, e)),
        }
    }

    notify_shell_changed();
    let success = installed_targets.len() == TARGETS.len() && errors.is_empty();
    (success, installed_targets)
}

pub fn uninstall() -> (bool, Vec<String>) {
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let mut cleaned = Vec::new();
    let mut errors = Vec::new();

    for &(key_path, _, desc) in TARGETS {
        match hkcu.delete_subkey_all(key_path) {
            Ok(_) => cleaned.push(desc.to_string()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => cleaned.push(desc.to_string()),
            Err(e) => errors.push(format!("{}: {}", desc, e)),
        }
    }

    notify_shell_changed();
    (errors.is_empty(), cleaned)
}

pub fn check_status(quick_commands: Option<&[Value]>) -> Value {
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let actions = menu_actions(quick_commands);
    let mut results = Vec::new();
    let mut installed_count = 0;

    for &(key_path, param, desc) in TARGETS {
        let mut installed = false;
        let mut label: Option<String> = None;
        let mut commands: Vec<String> = Vec::new();
        let mut error_str: Option<String> = None;

        match hkcu.open_subkey(key_path) {
            Ok(k) => {
                let lbl: String = k
                    .get_value("MUIVerb")
                    .or_else(|_| k.get_value(""))
                    .unwrap_or_default();
                label = Some(lbl.clone());

                for (idx, action) in actions.iter().enumerate() {
                    let path = format!(r"{}\shell\{}\command", key_path, action_key(idx + 1, &action.id));
                    if let Ok(ck) = hkcu.open_subkey(&path) {
                        if let Ok(cmd) = ck.get_value::<String, _>("") {
                            commands.push(format!("{}: {}", action.name, cmd));
                        }
                    }
                }
                if lbl == MENU_LABEL && commands.len() == actions.len() {
                    installed = true;
                    installed_count += 1;
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => error_str = Some(e.to_string()),
        }

        let first_cmd = commands.first().cloned();
        results.push(json!({
            "name": desc,
            "key": key_path,
            "param": param,
            "installed": installed,
            "label": label,
            "command": first_cmd,
            "commands": commands,
            "error": error_str
        }));
    }

    json!({
        "all_installed": installed_count == TARGETS.len(),
        "installed_count": installed_count,
        "total_count": TARGETS.len(),
        "targets": results
    })
}

pub fn print_status() -> i32 {
    let stat = check_status(None);
    println!("======================================================");
    println!("    Статус контекстного меню ContextAI (ПКМ)         ");
    println!("======================================================");
    if let Some(targets) = stat.get("targets").and_then(|t| t.as_array()) {
        for t in targets {
            let inst = t.get("installed").and_then(|v| v.as_bool()).unwrap_or(false);
            let name = t.get("name").and_then(|v| v.as_str()).unwrap_or("");
            let status_label = if inst {
                "[OK] УСТАНОВЛЕНО"
            } else {
                "[--] НЕ УСТАНОВЛЕНО"
            };
            println!("{:<20} : {}", status_label, name);
            if inst {
                let lbl = t.get("label").and_then(|v| v.as_str()).unwrap_or("");
                println!("      Название:  «{}»", lbl);
                if let Some(cmds) = t.get("commands").and_then(|c| c.as_array()) {
                    for c in cmds {
                        if let Some(cs) = c.as_str() {
                            println!("      {}", cs);
                        }
                    }
                }
            } else if let Some(err) = t.get("error").and_then(|e| e.as_str()) {
                println!("      Ошибка:    {}", err);
            }
        }
    }
    println!("------------------------------------------------------");
    let all = stat.get("all_installed").and_then(|v| v.as_bool()).unwrap_or(false);
    let ic = stat.get("installed_count").and_then(|v| v.as_u64()).unwrap_or(0);
    let tc = stat.get("total_count").and_then(|v| v.as_u64()).unwrap_or(3);
    if all {
        println!("[ИТОГ] Контекстное меню установлено полностью ({}/{}).", ic, tc);
        0
    } else {
        println!("[ИТОГ] Контекстное меню установлено частично или не установлено ({}/{}).", ic, tc);
        1
    }
}
