use crate::{config, hardware};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::env;
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Write};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

const CREATE_NO_WINDOW: u32 = 0x08000000;
pub const MIN_OLLAMA_VERSION: &str = "0.12.7";
pub const OLLAMA_STARTUP_TIMEOUT_SECS: u64 = 15;

static SERVER_PROC: Mutex<Option<Child>> = Mutex::new(None);

pub fn parse_version(v: &str) -> (u32, u32, u32) {
    let re = Regex::new(r"\d+").unwrap();
    let nums: Vec<u32> = re
        .find_iter(v)
        .take(3)
        .filter_map(|m| m.as_str().parse().ok())
        .collect();
    (
        nums.first().copied().unwrap_or(0),
        nums.get(1).copied().unwrap_or(0),
        nums.get(2).copied().unwrap_or(0),
    )
}

pub fn version_ok(version_str: &str) -> bool {
    parse_version(version_str) >= parse_version(MIN_OLLAMA_VERSION)
}

pub fn query_server_version(port: u16, timeout_ms: u64) -> Option<String> {
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_millis(timeout_ms))
        .build()
        .ok()?;
    let resp = client
        .get(format!("http://127.0.0.1:{}/api/version", port))
        .send()
        .ok()?;
    if !resp.status().is_success() {
        return None;
    }
    let data: Value = resp.json().ok()?;
    data.get("version")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
}

pub fn find_ollama_exe() -> Option<PathBuf> {
    let mut candidates = Vec::new();

    if let Some(paths) = env::var_os("PATH") {
        for p in env::split_paths(&paths) {
            let exe = p.join("ollama.exe");
            if exe.exists() {
                candidates.push(exe);
            }
        }
    }

    candidates.push(config::runtime_dir().join("ollama.exe"));
    if let Some(local) = env::var_os("LOCALAPPDATA") {
        candidates.push(
            PathBuf::from(local)
                .join("Programs")
                .join("Ollama")
                .join("ollama.exe"),
        );
    }

    candidates.into_iter().find(|c| c.exists())
}

pub fn get_ollama_exe_version(exe: &Path) -> Option<String> {
    let out = Command::new(exe)
        .arg("--version")
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .ok()?;
    let text = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let re = Regex::new(r"(\d+\.\d+\.\d+)").ok()?;
    re.captures(&text)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_string())
}

fn get_download_url() -> anyhow::Result<(String, String)> {
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(15))
        .user_agent("ContextAI-Utility")
        .build()?;
    let resp = client
        .get("https://api.github.com/repos/ollama/ollama/releases/latest")
        .header("Accept", "application/vnd.github+json")
        .send()?;
    let data: Value = resp.error_for_status()?.json()?;
    let re = Regex::new(r"^ollama-windows-amd64.*\.zip$")?;
    if let Some(assets) = data.get("assets").and_then(|a| a.as_array()) {
        for asset in assets {
            let name = asset.get("name").and_then(|v| v.as_str()).unwrap_or("");
            if re.is_match(name) {
                if let Some(url) = asset.get("browser_download_url").and_then(|u| u.as_str()) {
                    return Ok((url.to_string(), name.to_string()));
                }
            }
        }
    }
    anyhow::bail!("Ассет ollama-windows-amd64*.zip не найден в последнем релизе.")
}

pub fn download_ollama<F>(mut progress_cb: F) -> anyhow::Result<PathBuf>
where
    F: FnMut(&str, f64),
{
    progress_cb("Запрашиваем информацию о релизе…", 0.0);
    let (url, asset_name) = get_download_url()?;
    let runtime_dir = config::runtime_dir();
    fs::create_dir_all(&runtime_dir)?;
    let zip_path = runtime_dir.join(&asset_name);

    progress_cb(&format!("Скачиваем {}…", asset_name), 0.02);

    let mut downloaded = fs::metadata(&zip_path).map(|m| m.len()).unwrap_or(0);
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(300))
        .user_agent("ContextAI-Utility")
        .build()?;

    let mut req = client.get(&url);
    if downloaded > 0 {
        req = req.header("Range", format!("bytes={}-", downloaded));
    }

    let mut resp = req.send()?;
    if resp.status().as_u16() != 416 {
        resp = resp.error_for_status()?;
        let content_len = resp.content_length().unwrap_or(0);
        let total = content_len + downloaded;
        let mut file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&zip_path)?;
        let mut buf = vec![0u8; 256 * 1024];
        loop {
            let n = resp.read(&mut buf)?;
            if n == 0 {
                break;
            }
            file.write_all(&buf[..n])?;
            downloaded += n as u64;
            if total > 0 {
                let frac = (downloaded as f64 / total as f64).min(0.8);
                let mb = downloaded as f64 / (1024.0 * 1024.0);
                progress_cb(&format!("Скачивание… {:.0} МБ", mb), frac);
            }
        }
    }

    progress_cb("Распаковываем…", 0.85);
    let zip_file = File::open(&zip_path)?;
    let mut archive = zip::ZipArchive::new(zip_file)?;
    archive.extract(&runtime_dir)?;
    let _ = fs::remove_file(&zip_path);

    let exe = runtime_dir.join("ollama.exe");
    if !exe.exists() {
        anyhow::bail!("ollama.exe не найден после распаковки.");
    }
    progress_cb("Ollama установлена", 1.0);
    Ok(exe)
}

pub fn start_server(
    exe: &Path,
    port: u16,
    models_dir: &Path,
    server_env: Option<&HashMap<String, String>>,
) -> bool {
    let mut cmd = Command::new(exe);
    cmd.arg("serve")
        .env("OLLAMA_HOST", format!("127.0.0.1:{}", port))
        .env("OLLAMA_MODELS", models_dir.to_string_lossy().to_string())
        .creation_flags(CREATE_NO_WINDOW)
        .stdout(Stdio::null())
        .stderr(Stdio::null());

    if let Some(env_map) = server_env {
        for (k, v) in env_map {
            cmd.env(k, v);
        }
    }

    match cmd.spawn() {
        Ok(child) => {
            if let Ok(mut guard) = SERVER_PROC.lock() {
                *guard = Some(child);
            }
        }
        Err(_) => return false,
    }

    let deadline = Instant::now() + Duration::from_secs(OLLAMA_STARTUP_TIMEOUT_SECS);
    while Instant::now() < deadline {
        if query_server_version(port, 500).is_some() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(300));
    }
    false
}

pub fn stop_server() {
    if let Ok(mut guard) = SERVER_PROC.lock() {
        if let Some(mut child) = guard.take() {
            let pid = child.id();
            let _ = Command::new("taskkill")
                .args(["/F", "/T", "/PID", &pid.to_string()])
                .creation_flags(CREATE_NO_WINDOW)
                .status();
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

pub fn list_models(port: u16) -> Vec<Value> {
    let Ok(client) = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(5))
        .build()
    else {
        return Vec::new();
    };
    let Ok(resp) = client
        .get(format!("http://127.0.0.1:{}/api/tags", port))
        .send()
    else {
        return Vec::new();
    };
    let Ok(data) = resp.json::<Value>() else {
        return Vec::new();
    };
    data.get("models")
        .and_then(|m| m.as_array())
        .cloned()
        .unwrap_or_default()
}

pub fn model_exists(model: &str, port: u16) -> bool {
    let prefix = model.split(':').next().unwrap_or(model);
    list_models(port).iter().any(|m| {
        let name = m.get("name").and_then(|n| n.as_str()).unwrap_or("");
        name == model || name.starts_with(prefix)
    })
}

pub fn pull_model<F>(model: &str, port: u16, mut progress_cb: F) -> bool
where
    F: FnMut(&str, f64),
{
    let max_retries = 3;
    let mut last_report = Instant::now() - Duration::from_secs(1);
    let mut last_pct: i32 = -1;

    for attempt in 0..max_retries {
        let Ok(client) = reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(3600))
            .build()
        else {
            return false;
        };

        let res = client
            .post(format!("http://127.0.0.1:{}/api/pull", port))
            .json(&json!({"name": model, "stream": true}))
            .send();

        match res.and_then(|r| r.error_for_status()) {
            Ok(resp) => {
                let reader = BufReader::new(resp);
                for line_res in reader.lines() {
                    let Ok(line) = line_res else { break };
                    if line.trim().is_empty() {
                        continue;
                    }
                    let Ok(data) = serde_json::from_str::<Value>(&line) else {
                        continue;
                    };
                    let status = data.get("status").and_then(|v| v.as_str()).unwrap_or("");
                    let completed = data.get("completed").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let total = data.get("total").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let frac = if total > 0.0 { completed / total } else { 0.0 };

                    let (pct, display) = if total > 0.0 {
                        let p = (frac * 100.0) as i32;
                        let c_mb = completed / (1024.0 * 1024.0);
                        let t_mb = total / (1024.0 * 1024.0);
                        (
                            p,
                            format!("{} {}% ({:.0}/{:.0} МБ)", status, p, c_mb, t_mb),
                        )
                    } else {
                        (0, status.to_string())
                    };

                    if last_report.elapsed() >= Duration::from_millis(150)
                        || pct != last_pct
                        || matches!(
                            status,
                            "success" | "verifying sha256 digest" | "writing manifest"
                        )
                    {
                        last_report = Instant::now();
                        last_pct = pct;
                        progress_cb(&display, frac);
                    }
                    if status == "success" {
                        return true;
                    }
                }
                return true;
            }
            Err(_) => {
                if attempt + 1 < max_retries {
                    progress_cb(
                        &format!(
                            "Потеря связи, докачка (попытка {}/{})…",
                            attempt + 2,
                            max_retries
                        ),
                        0.0,
                    );
                    std::thread::sleep(Duration::from_millis(2500));
                } else {
                    return false;
                }
            }
        }
    }
    false
}

pub fn get_capabilities(model: &str, port: u16) -> Value {
    let fallback = json!({
        "available": false,
        "vision": false,
        "tools": false,
        "thinking": false
    });
    let Ok(client) = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(10))
        .build()
    else {
        return fallback;
    };
    let Ok(resp) = client
        .post(format!("http://127.0.0.1:{}/api/show", port))
        .json(&json!({"name": model}))
        .send()
    else {
        return fallback;
    };
    let Ok(data) = resp.json::<Value>() else {
        return fallback;
    };

    let caps_raw: Vec<&str> = data
        .get("capabilities")
        .and_then(|c| c.as_array())
        .map(|arr| arr.iter().filter_map(|v| v.as_str()).collect())
        .unwrap_or_default();

    let thinking_obj = data.get("thinking").and_then(|t| t.as_object());
    let thinking_values = thinking_obj.and_then(|t| t.get("values")).cloned();
    let thinking_default = thinking_obj.and_then(|t| t.get("default")).cloned();

    let mut supports_thinking = caps_raw.contains(&"thinking");
    if let Some(arr) = thinking_values.as_ref().and_then(|v| v.as_array()) {
        supports_thinking = !arr.is_empty() && !(arr.len() == 1 && arr[0].as_bool() == Some(false));
    }
    let m_low = model.to_lowercase();
    if m_low.contains("qwen3") || m_low.contains("deepseek-r1") || m_low.contains("qwq") {
        supports_thinking = true;
    }

    json!({
        "available": true,
        "vision": caps_raw.contains(&"vision"),
        "tools": caps_raw.contains(&"tools"),
        "thinking": supports_thinking,
        "thinking_values": thinking_values,
        "thinking_default": thinking_default
    })
}

pub fn import_gguf(gguf_path: &str, model_name: &str, port: u16) -> bool {
    let modelfile = format!("FROM {}\n", gguf_path);
    let Ok(client) = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(300))
        .build()
    else {
        return false;
    };
    client
        .post(format!("http://127.0.0.1:{}/api/create", port))
        .json(&json!({"name": model_name, "modelfile": modelfile}))
        .send()
        .map(|r| r.status().is_success())
        .unwrap_or(false)
}

pub fn delete_model(model: &str, port: u16) -> bool {
    let Ok(client) = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(10))
        .build()
    else {
        return false;
    };
    client
        .delete(format!("http://127.0.0.1:{}/api/delete", port))
        .json(&json!({"name": model}))
        .send()
        .map(|r| r.status().is_success())
        .unwrap_or(false)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SetupStep {
    pub id: String,
    pub label: String,
    pub status: String,
    pub progress: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SetupState {
    pub steps: Vec<SetupStep>,
    pub error: Option<String>,
    pub done: bool,
}

impl Default for SetupState {
    fn default() -> Self {
        Self {
            steps: vec![
                SetupStep {
                    id: "server".to_string(),
                    label: "Проверка Ollama".to_string(),
                    status: "pending".to_string(),
                    progress: 0.0,
                },
                SetupStep {
                    id: "model".to_string(),
                    label: "Загрузка модели".to_string(),
                    status: "pending".to_string(),
                    progress: 0.0,
                },
                SetupStep {
                    id: "capabilities".to_string(),
                    label: "Определение возможностей".to_string(),
                    status: "pending".to_string(),
                    progress: 0.0,
                },
                SetupStep {
                    id: "hardware".to_string(),
                    label: "Настройка под железо".to_string(),
                    status: "pending".to_string(),
                    progress: 0.0,
                },
            ],
            error: None,
            done: false,
        }
    }
}

impl SetupState {
    pub fn set_step(&mut self, id: &str, status: &str, label: Option<&str>, progress: Option<f64>) {
        if let Some(s) = self.steps.iter_mut().find(|s| s.id == id) {
            s.status = status.to_string();
            if let Some(l) = label {
                s.label = l.to_string();
            }
            if let Some(p) = progress {
                s.progress = p;
            } else if status == "done" {
                s.progress = 1.0;
            }
        }
    }
}

pub fn run_setup<P, D, E>(app_cfg: &mut Value, mut on_progress: P, mut on_done: D, mut on_error: E) -> bool
where
    P: FnMut(&SetupState),
    D: FnMut(&Value),
    E: FnMut(&str),
{
    let mut state = SetupState::default();
    let mut port = app_cfg
        .get("ollama_port")
        .and_then(|v| v.as_u64())
        .unwrap_or(11434) as u16;
    let model = app_cfg
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or("qwen3-vl:2b")
        .to_string();

    state.set_step("server", "running", Some("Проверка запущенного Ollama…"), None);
    on_progress(&state);

    let existing_ver = query_server_version(port, 1000);
    let mut server_mode;
    if let Some(ref ver) = existing_ver {
        if version_ok(ver) {
            if !list_models(port).is_empty() {
                server_mode = "external";
            } else {
                // Внешний сервер запущен с пустым каталогом моделей; поднимаем свой сервер с config::models_dir()
                port = 11500;
                app_cfg["ollama_port"] = json!(port);
                server_mode = "own";
            }
        } else {
            port = 11500;
            app_cfg["ollama_port"] = json!(port);
            server_mode = "own";
        }
    } else {
        server_mode = "own";
    }

    if server_mode != "external" {
        let mut exe_path = find_ollama_exe().filter(|e| {
            get_ollama_exe_version(e)
                .map(|v| version_ok(&v))
                .unwrap_or(false)
        });

        if exe_path.is_none() {
            state.set_step("server", "running", Some("Скачивание Ollama…"), Some(0.0));
            on_progress(&state);
            match download_ollama(|s, f| {
                state.set_step("server", "running", Some(s), Some(f));
                on_progress(&state);
            }) {
                Ok(p) => exe_path = Some(p),
                Err(e) => {
                    let err = e.to_string();
                    state.set_step("server", "error", Some(&format!("Ошибка: {}", err)), None);
                    state.error = Some(err.clone());
                    on_progress(&state);
                    on_error(&err);
                    return false;
                }
            }
        }

        state.set_step("server", "running", Some("Запуск Ollama…"), None);
        on_progress(&state);
        let hw = hardware::detect();
        let profile = hardware::choose_profile(&hw);
        let Some(exe) = exe_path else { return false };
        if !start_server(&exe, port, &config::models_dir(), Some(&profile.server_env)) {
            let err = "Не удалось запустить Ollama.".to_string();
            state.set_step("server", "error", Some(&err), None);
            state.error = Some(err.clone());
            on_progress(&state);
            on_error(&err);
            return false;
        }
    }

    app_cfg["server_mode"] = json!(server_mode);
    state.set_step("server", "done", Some("Ollama готова"), Some(1.0));
    on_progress(&state);

    // Шаг 2: Модель
    state.set_step(
        "model",
        "running",
        Some(&format!("Проверка модели {}…", model)),
        None,
    );
    on_progress(&state);

    if !model_exists(&model, port) {
        state.set_step(
            "model",
            "running",
            Some(&format!("Загрузка {}…", model)),
            Some(0.0),
        );
        on_progress(&state);
        let ok = pull_model(&model, port, |status, frac| {
            state.set_step("model", "running", Some(status), Some(frac));
            on_progress(&state);
        });
        if !ok {
            let err = format!("Не удалось загрузить модель {}.", model);
            state.set_step("model", "error", Some(&err), None);
            state.error = Some(err.clone());
            on_progress(&state);
            on_error(&err);
            return false;
        }
    }

    state.set_step(
        "model",
        "done",
        Some(&format!("Модель {} готова", model)),
        Some(1.0),
    );
    on_progress(&state);

    // Шаг 3: Capabilities
    state.set_step(
        "capabilities",
        "running",
        Some("Определение возможностей модели…"),
        None,
    );
    on_progress(&state);
    let caps = get_capabilities(&model, port);
    app_cfg["capabilities"] = caps.clone();
    let v_ok = if caps["vision"].as_bool() == Some(true) { "✓" } else { "—" };
    let t_ok = if caps["tools"].as_bool() == Some(true) { "✓" } else { "—" };
    let th_ok = if caps["thinking"].as_bool() == Some(true) { "✓" } else { "—" };
    state.set_step(
        "capabilities",
        "done",
        Some(&format!("Vision: {}, Tools: {}, Think: {}", v_ok, t_ok, th_ok)),
        Some(1.0),
    );
    on_progress(&state);

    // Шаг 4: Железо
    state.set_step("hardware", "running", Some("Автонастройка под железо…"), None);
    on_progress(&state);
    let hw = hardware::detect();
    let fp = hardware::fingerprint(&hw);
    let old_fp = app_cfg
        .get("hardware")
        .and_then(|h| h.get("fingerprint"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();

    let auto_hw = app_cfg
        .get("auto_hardware")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    let profile_empty = app_cfg
        .get("profile")
        .and_then(|p| p.as_object())
        .map_or(true, |o| o.is_empty());

    if auto_hw && (profile_empty || old_fp != fp) {
        let profile = hardware::choose_profile(&hw);
        let mut profile_data = profile.to_value();
        let mode = app_cfg
            .get("hardware_mode")
            .and_then(|v| v.as_str())
            .unwrap_or("auto");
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
        app_cfg["num_ctx"] = profile_data["num_ctx"].clone();
        app_cfg["keep_alive"] = profile_data["keep_alive"].clone();
        app_cfg["profile"] = profile_data;
        let mut hw_val = serde_json::to_value(&hw).unwrap_or_else(|_| json!({}));
        if let Some(obj) = hw_val.as_object_mut() {
            obj.insert("fingerprint".to_string(), json!(fp));
        }
        app_cfg["hardware"] = hw_val;
    }

    state.set_step("hardware", "done", Some("Готово"), Some(1.0));
    state.done = true;
    on_progress(&state);

    let _ = config::save(app_cfg);
    on_done(app_cfg);
    true
}
