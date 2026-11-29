use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::os::windows::process::CommandExt;
use std::process::Command;
use std::time::Duration;
use sysinfo::System;
use winreg::enums::HKEY_LOCAL_MACHINE;
use winreg::RegKey;

const CREATE_NO_WINDOW: u32 = 0x08000000;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GPUInfo {
    pub name: String,
    pub vram_total_mb: u64,
    pub vram_free_mb: u64,
    pub driver_version: String,
    pub gpu_type: String,
    pub is_discrete: bool,
}

impl Default for GPUInfo {
    fn default() -> Self {
        Self {
            name: "Unknown".to_string(),
            vram_total_mb: 0,
            vram_free_mb: 0,
            driver_version: String::new(),
            gpu_type: "none".to_string(),
            is_discrete: false,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HardwareInfo {
    pub ram_total_mb: u64,
    pub ram_free_mb: u64,
    pub physical_cores: usize,
    pub logical_cores: usize,
    pub gpu: GPUInfo,
    pub on_battery: bool,
}

impl Default for HardwareInfo {
    fn default() -> Self {
        Self {
            ram_total_mb: 0,
            ram_free_mb: 0,
            physical_cores: 1,
            logical_cores: 1,
            gpu: GPUInfo::default(),
            on_battery: false,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Profile {
    pub num_ctx: u64,
    pub num_gpu: i32,
    pub keep_alive: String,
    pub server_env: HashMap<String, String>,
    pub num_thread: usize,
    pub image_max_side: u32,
    pub mode: String,
}

impl Default for Profile {
    fn default() -> Self {
        Self {
            num_ctx: 4096,
            num_gpu: 0,
            keep_alive: "10m".to_string(),
            server_env: HashMap::new(),
            num_thread: 0,
            image_max_side: 1280,
            mode: "auto".to_string(),
        }
    }
}

impl Profile {
    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).unwrap_or_else(|_| json!({}))
    }
}

fn detect_nvidia_smi() -> Option<GPUInfo> {
    let out = Command::new("nvidia-smi")
        .args([
            "--query-gpu=name,memory.total,memory.free,driver_version",
            "--format=csv,noheader,nounits",
        ])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let line = text.lines().next()?.trim();
    let parts: Vec<&str> = line.split(',').map(|s| s.trim()).collect();
    if parts.len() >= 4 {
        Some(GPUInfo {
            name: parts[0].to_string(),
            vram_total_mb: parts[1].parse().unwrap_or(0),
            vram_free_mb: parts[2].parse().unwrap_or(0),
            driver_version: parts[3].to_string(),
            gpu_type: "nvidia".to_string(),
            is_discrete: true,
        })
    } else {
        None
    }
}

fn read_vram_registry() -> u64 {
    let hklm = RegKey::predef(HKEY_LOCAL_MACHINE);
    let key_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}";
    let Ok(base) = hklm.open_subkey(key_path) else {
        return 0;
    };

    for sub_res in base.enum_keys() {
        let Ok(sub_name) = sub_res else { continue };
        if !sub_name.chars().all(|c| c.is_ascii_digit()) {
            continue;
        }
        if let Ok(k) = base.open_subkey(&sub_name) {
            for val_name in [
                "HardwareInformation.qwMemorySize",
                "HardwareInformation.MemorySize",
                "qwMemorySize",
            ] {
                if let Ok(v) = k.get_value::<u64, _>(val_name) {
                    if v > 0 {
                        return v;
                    }
                }
                if let Ok(v) = k.get_value::<u32, _>(val_name) {
                    if v > 0 {
                        return v as u64;
                    }
                }
            }
        }
        if let Ok(hk) = base.open_subkey(format!(r"{}\HardwareInformation", sub_name)) {
            for val_name in ["qwMemorySize", "MemorySize"] {
                if let Ok(v) = hk.get_value::<u64, _>(val_name) {
                    if v > 0 {
                        return v;
                    }
                }
                if let Ok(v) = hk.get_value::<u32, _>(val_name) {
                    if v > 0 {
                        return v as u64;
                    }
                }
            }
        }
    }
    0
}

fn detect_registry_or_wmi_gpu() -> Option<GPUInfo> {
    let vram_from_reg = read_vram_registry();

    // Сначала читаем из реестра адаптеров (мгновенно, без запуска powershell)
    let hklm = RegKey::predef(HKEY_LOCAL_MACHINE);
    let key_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}";
    let mut best_gpu: Option<GPUInfo> = None;

    if let Ok(base) = hklm.open_subkey(key_path) {
        for sub_res in base.enum_keys() {
            let Ok(sub_name) = sub_res else { continue };
            if !sub_name.chars().all(|c| c.is_ascii_digit()) {
                continue;
            }
            let Ok(k) = base.open_subkey(&sub_name) else { continue };
            let name: String = k
                .get_value("DriverDesc")
                .or_else(|_| k.get_value("HardwareInformation.AdapterString"))
                .unwrap_or_default();
            let name = name.trim().to_string();
            if name.is_empty() {
                continue;
            }
            let name_lower = name.to_lowercase();
            if ["microsoft basic", "remote display", "virtual", "rdp"]
                .iter()
                .any(|skip| name_lower.contains(skip))
            {
                continue;
            }
            let gpu_type = if name_lower.contains("nvidia") {
                "nvidia"
            } else if name_lower.contains("amd") || name_lower.contains("radeon") {
                "amd"
            } else if name_lower.contains("intel") {
                "intel"
            } else {
                "none"
            };
            let driver_version: String = k.get_value("DriverVersion").unwrap_or_default();
            let vram_bytes = k
                .get_value::<u64, _>("HardwareInformation.qwMemorySize")
                .or_else(|_| k.get_value::<u32, _>("HardwareInformation.MemorySize").map(|v| v as u64))
                .unwrap_or(vram_from_reg);

            let is_discrete = matches!(gpu_type, "nvidia" | "amd");
            let candidate = GPUInfo {
                name,
                vram_total_mb: vram_bytes / (1024 * 1024),
                vram_free_mb: 0,
                driver_version,
                gpu_type: gpu_type.to_string(),
                is_discrete,
            };

            match &best_gpu {
                None => best_gpu = Some(candidate),
                Some(curr) if candidate.is_discrete && !curr.is_discrete => best_gpu = Some(candidate),
                Some(curr) if candidate.vram_total_mb > curr.vram_total_mb => best_gpu = Some(candidate),
                _ => {}
            }
        }
    }

    best_gpu
}

fn check_on_battery() -> bool {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::Power::{GetSystemPowerStatus, SYSTEM_POWER_STATUS};
        let mut status: SYSTEM_POWER_STATUS = std::mem::zeroed();
        if GetSystemPowerStatus(&mut status) != 0 {
            return status.ACLineStatus == 0;
        }
    }
    false
}

pub fn detect() -> HardwareInfo {
    let mut sys = System::new();
    sys.refresh_memory();

    let ram_total_mb = sys.total_memory() / (1024 * 1024);
    let ram_free_mb = sys.available_memory() / (1024 * 1024);
    let physical_cores = sys.physical_core_count().unwrap_or(1).max(1);
    let logical_cores = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(physical_cores)
        .max(1);

    let on_battery = check_on_battery();
    let gpu = detect_nvidia_smi()
        .or_else(detect_registry_or_wmi_gpu)
        .unwrap_or_default();

    HardwareInfo {
        ram_total_mb,
        ram_free_mb,
        physical_cores,
        logical_cores,
        gpu,
        on_battery,
    }
}

pub fn fingerprint(hw: &HardwareInfo) -> String {
    let data = format!(
        "{}:{}:{}:{}",
        hw.gpu.name, hw.gpu.vram_total_mb, hw.ram_total_mb, hw.physical_cores
    );
    let mut hasher = Sha256::new();
    hasher.update(data.as_bytes());
    let hex = format!("{:x}", hasher.finalize());
    hex.chars().take(16).collect()
}

pub fn choose_profile(hw: &HardwareInfo) -> Profile {
    let vram_gb = if hw.gpu.is_discrete {
        hw.gpu.vram_total_mb as f64 / 1024.0
    } else {
        0.0
    };
    let ram_gb = hw.ram_total_mb as f64 / 1024.0;

    let mut base_env = HashMap::new();
    base_env.insert("OLLAMA_NUM_PARALLEL".to_string(), "1".to_string());
    base_env.insert("OLLAMA_MAX_LOADED_MODELS".to_string(), "1".to_string());

    let battery_cap = hw.on_battery;
    let image_side = if ram_gb >= 6.0 { 1280 } else { 768 };

    if hw.gpu.is_discrete && vram_gb >= 2.0 {
        let mut gpu_env = base_env;
        gpu_env.insert("OLLAMA_FLASH_ATTENTION".to_string(), "1".to_string());
        gpu_env.insert("OLLAMA_KV_CACHE_TYPE".to_string(), "q8_0".to_string());

        let mut ctx = if vram_gb >= 12.0 {
            32768
        } else if vram_gb >= 8.0 {
            16384
        } else if vram_gb >= 6.0 {
            12288
        } else if vram_gb >= 4.0 {
            8192
        } else {
            4096
        };

        let keep_alive = if battery_cap {
            ctx = ctx.min(4096);
            "2m"
        } else if vram_gb >= 8.0 {
            "30m"
        } else if vram_gb >= 6.0 {
            "20m"
        } else if vram_gb >= 4.0 {
            "15m"
        } else {
            "10m"
        };

        return Profile {
            num_ctx: ctx,
            num_gpu: -1,
            keep_alive: keep_alive.to_string(),
            server_env: gpu_env,
            num_thread: 0,
            image_max_side: image_side,
            mode: "auto".to_string(),
        };
    }

    let mut ctx = if ram_gb >= 16.0 {
        8192
    } else if ram_gb >= 8.0 {
        4096
    } else {
        2048
    };

    let keep_alive = if battery_cap {
        ctx = ctx.min(4096);
        "2m"
    } else {
        "10m"
    };

    Profile {
        num_ctx: ctx,
        num_gpu: 0,
        keep_alive: keep_alive.to_string(),
        server_env: base_env,
        num_thread: hw.physical_cores,
        image_max_side: image_side,
        mode: "auto".to_string(),
    }
}

pub fn calibrate(profile: &Profile, ollama_url: &str, model: &str) -> (f64, Profile) {
    let mut tps = 0.0;
    let payload = json!({
        "model": model,
        "prompt": "Привет",
        "stream": false,
        "options": {
            "num_ctx": profile.num_ctx,
            "num_gpu": profile.num_gpu,
            "num_predict": 20
        }
    });

    if let Ok(client) = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(90))
        .build()
    {
        if let Ok(resp) = client
            .post(format!("{}/api/generate", ollama_url))
            .json(&payload)
            .send()
        {
            if let Ok(data) = resp.json::<Value>() {
                let eval_count = data.get("eval_count").and_then(|v| v.as_f64()).unwrap_or(0.0);
                let eval_duration = data.get("eval_duration").and_then(|v| v.as_f64()).unwrap_or(1.0);
                if eval_duration > 0.0 {
                    tps = ((eval_count / eval_duration * 1e9) * 10.0).round() / 10.0;
                }
            }
        }
    }
    (tps, profile.clone())
}
