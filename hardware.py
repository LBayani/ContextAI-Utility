"""
hardware.py — детект железа, подбор профиля, калибровка.
Публичный API:
  detect() -> HardwareInfo
  choose_profile(hw, model_size_gb) -> Profile   ← чистая функция (покрыта тестами)
  fingerprint(hw) -> str
  calibrate(profile, ollama_url) -> Profile       (async-friendly, запускать в потоке)
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import winreg
from dataclasses import dataclass, field, asdict
from typing import Optional

import psutil

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class GPUInfo:
    name: str = "Unknown"
    vram_total_mb: int = 0          # МБ
    vram_free_mb: int = 0           # МБ
    driver_version: str = ""
    gpu_type: str = "none"          # nvidia / amd / intel / none
    is_discrete: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class HardwareInfo:
    ram_total_mb: int = 0
    ram_free_mb: int = 0
    physical_cores: int = 1
    logical_cores: int = 1
    gpu: GPUInfo = field(default_factory=GPUInfo)
    on_battery: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Profile:
    num_ctx: int = 4096
    num_gpu: int = 0                # 0 = CPU-only; -1 = все слои
    keep_alive: str = "10m"
    server_env: dict[str, str] = field(default_factory=dict)
    num_thread: int = 0             # 0 = Ollama сам выбирает
    image_max_side: int = 1280
    mode: str = "auto"

    def to_dict(self) -> dict:
        return asdict(self)


# ─── Детект железа ────────────────────────────────────────────────────────────

def _detect_nvidia_smi() -> Optional[GPUInfo]:
    try:
        out = subprocess.check_output(
            ["nvidia-smi",
             "--query-gpu=name,memory.total,memory.free,driver_version",
             "--format=csv,noheader,nounits"],
            timeout=5, stderr=subprocess.DEVNULL
        ).decode(errors="replace").strip()
        parts = [p.strip() for p in out.split(",")]
        if len(parts) >= 4:
            return GPUInfo(
                name=parts[0],
                vram_total_mb=int(parts[1]),
                vram_free_mb=int(parts[2]),
                driver_version=parts[3],
                gpu_type="nvidia",
                is_discrete=True,
            )
    except Exception:
        pass
    return None


def _detect_wmi_gpu() -> Optional[GPUInfo]:
    """Fallback через WMI (COM / CIM) для AMD/Intel (и NVIDIA без nvidia-smi)."""
    controllers_data = []

    # 1. Попытка через win32com.client (входит в pywin32)
    try:
        import win32com.client
        wmi_obj = win32com.client.GetObject(r"winmgmts:\\.\root\cimv2")
        records = wmi_obj.ExecQuery("SELECT Name, AdapterRAM, DriverVersion FROM Win32_VideoController")
        for rec in records:
            controllers_data.append({
                "Name": getattr(rec, "Name", "") or "",
                "AdapterRAM": getattr(rec, "AdapterRAM", 0) or 0,
                "DriverVersion": getattr(rec, "DriverVersion", "") or "",
            })
    except Exception as exc:
        logger.debug("win32com WMI query failed: %s", exc)

    # 2. Если COM не сработал — fallback через PowerShell CIM
    if not controllers_data:
        try:
            cmd = [
                "powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_VideoController | Select-Object Name, AdapterRAM, DriverVersion | ConvertTo-Json -Compress"
            ]
            raw = subprocess.check_output(cmd, timeout=5, stderr=subprocess.DEVNULL).decode(errors="replace").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    controllers_data = [parsed]
                elif isinstance(parsed, list):
                    controllers_data = parsed
        except Exception as exc:
            logger.debug("PowerShell CIM query failed: %s", exc)

    if not controllers_data:
        return None

    best_gpu: Optional[GPUInfo] = None
    vram_from_reg = _read_vram_registry()

    for item in controllers_data:
        name = str(item.get("Name") or "Unknown").strip()
        name_lower = name.lower()

        # Игнорируем виртуальные и базовые адаптеры
        if any(skip in name_lower for skip in ("microsoft basic", "remote display", "virtual", "rdp")):
            continue

        if "nvidia" in name_lower:
            gpu_type = "nvidia"
        elif "amd" in name_lower or "radeon" in name_lower:
            gpu_type = "amd"
        elif "intel" in name_lower:
            gpu_type = "intel"
        else:
            gpu_type = "none"

        vram_bytes = vram_from_reg
        if not vram_bytes:
            try:
                adapter_ram = int(item.get("AdapterRAM") or 0)
                if adapter_ram > 0:
                    vram_bytes = adapter_ram
            except (ValueError, TypeError):
                vram_bytes = 0

        is_discrete = gpu_type in ("nvidia", "amd")
        candidate = GPUInfo(
            name=name,
            vram_total_mb=max(0, vram_bytes // (1024 * 1024)),
            vram_free_mb=0,
            driver_version=str(item.get("DriverVersion") or ""),
            gpu_type=gpu_type,
            is_discrete=is_discrete,
        )

        if best_gpu is None:
            best_gpu = candidate
        elif candidate.is_discrete and not best_gpu.is_discrete:
            best_gpu = candidate
        elif candidate.vram_total_mb > best_gpu.vram_total_mb:
            best_gpu = candidate

    return best_gpu


def _read_vram_registry() -> int:
    """Читаем точный объём VRAM из реестра (обходим ограничение 4 ГБ в WMI)."""
    try:
        key_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as base:
            i = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(base, i)
                    i += 1
                    if not sub_name.isdigit():
                        continue

                    # 1. Значения непосредственно в ключе адаптера (0000, 0001 и т.д.)
                    try:
                        with winreg.OpenKey(base, sub_name) as k:
                            for val_name in (
                                "HardwareInformation.qwMemorySize",
                                "HardwareInformation.MemorySize",
                                "qwMemorySize",
                            ):
                                try:
                                    val, _ = winreg.QueryValueEx(k, val_name)
                                    if val and int(val) > 0:
                                        return int(val)
                                except FileNotFoundError:
                                    pass
                    except OSError:
                        pass

                    # 2. Подраздел HardwareInformation (для части драйверов)
                    try:
                        with winreg.OpenKey(base, sub_name + r"\HardwareInformation") as hk:
                            for val_name in ("qwMemorySize", "MemorySize"):
                                try:
                                    val, _ = winreg.QueryValueEx(hk, val_name)
                                    if val and int(val) > 0:
                                        return int(val)
                                except FileNotFoundError:
                                    pass
                    except OSError:
                        pass
                except OSError:
                    break
    except Exception as exc:
        logger.debug("Registry VRAM read failed: %s", exc)
    return 0


def detect() -> HardwareInfo:
    """Собираем полную информацию о железе. Все ошибки перехватываются."""
    hw = HardwareInfo()
    try:
        vm = psutil.virtual_memory()
        hw.ram_total_mb = vm.total // (1024 * 1024)
        hw.ram_free_mb = vm.available // (1024 * 1024)
        hw.physical_cores = psutil.cpu_count(logical=False) or 1
        hw.logical_cores = psutil.cpu_count(logical=True) or 1
    except Exception as exc:
        logger.warning("RAM/CPU detect failed: %s", exc)

    try:
        bat = psutil.sensors_battery()
        hw.on_battery = bat is not None and not bat.power_plugged
    except Exception:
        pass

    # NVIDIA через nvidia-smi
    gpu = _detect_nvidia_smi()
    if gpu is None:
        gpu = _detect_wmi_gpu()
    if gpu is not None:
        hw.gpu = gpu

    return hw


def fingerprint(hw: HardwareInfo) -> str:
    """Хэш конфигурации железа для определения смены оборудования."""
    data = f"{hw.gpu.name}:{hw.gpu.vram_total_mb}:{hw.ram_total_mb}:{hw.physical_cores}"
    return hashlib.sha256(data.encode()).hexdigest()[:16]


# ─── Подбор профиля (чистая функция) ─────────────────────────────────────────

def choose_profile(hw: HardwareInfo, model_size_gb: float = 2.0) -> Profile:
    """
    Выбираем профиль на основе железа и размера модели.
    Это чистая функция — все ветки покрыты тестами.
    """
    gpu = hw.gpu
    vram_gb = gpu.vram_total_mb / 1024.0 if gpu.is_discrete else 0.0
    ram_gb = hw.ram_total_mb / 1024.0

    base_env = {
        "OLLAMA_NUM_PARALLEL": "1",
        "OLLAMA_MAX_LOADED_MODELS": "1",
    }

    # Режим батареи — ограничиваем
    battery_cap = hw.on_battery

    # Изображения — размер стороны
    image_side = 1280 if ram_gb >= 6 else 768

    # ── GPU режим ─────────────────────────────────────────────────────────────
    if gpu.is_discrete and vram_gb >= 2.0:
        gpu_env = {**base_env, "FLASH_ATTENTION": "1", "OLLAMA_KV_CACHE_TYPE": "q8_0"}

        if vram_gb >= 12:
            ctx = 32768
        elif vram_gb >= 8:
            ctx = 16384
        elif vram_gb >= 6:
            ctx = 12288
        elif vram_gb >= 4:
            ctx = 8192
        else:
            ctx = 4096  # 2–4 ГБ, будет уточнено калибровкой

        if battery_cap:
            ctx = min(ctx, 4096)
            keep_alive = "2m"
        elif vram_gb >= 12:
            keep_alive = "30m"
        elif vram_gb >= 8:
            keep_alive = "30m"
        elif vram_gb >= 6:
            keep_alive = "20m"
        elif vram_gb >= 4:
            keep_alive = "15m"
        else:
            keep_alive = "10m"

        return Profile(
            num_ctx=ctx,
            num_gpu=-1,  # все слои
            keep_alive=keep_alive,
            server_env=gpu_env,
            image_max_side=image_side,
        )

    # ── CPU режим ─────────────────────────────────────────────────────────────
    if ram_gb >= 16:
        ctx = 8192
    elif ram_gb >= 8:
        ctx = 4096
    else:
        ctx = 2048

    if battery_cap:
        ctx = min(ctx, 4096)
        keep_alive = "2m"
    else:
        keep_alive = "10m"

    return Profile(
        num_ctx=ctx,
        num_gpu=0,  # CPU-only
        keep_alive=keep_alive,
        server_env=base_env,
        num_thread=hw.physical_cores,
        image_max_side=image_side,
    )


# ─── Калибровка (запускать в потоке) ─────────────────────────────────────────

def calibrate(profile: Profile, ollama_url: str, model: str) -> dict:
    """
    Запускаем тестовый запрос к Ollama, замеряем скорость.
    Возвращает {'tokens_per_sec': float, 'profile': Profile}
    Не бросает исключений — при ошибке возвращает profile без изменений.
    """
    import httpx  # noqa: PLC0415

    result = {"tokens_per_sec": 0.0, "profile": profile}
    try:
        payload = {
            "model": model,
            "prompt": "Привет",
            "stream": False,
            "options": {
                "num_ctx": profile.num_ctx,
                "num_gpu": profile.num_gpu,
                "num_predict": 20,
            },
        }
        resp = httpx.post(f"{ollama_url}/api/generate", json=payload, timeout=90)
        resp.raise_for_status()
        data = resp.json()
        eval_count = data.get("eval_count", 0)
        eval_duration = data.get("eval_duration", 1)  # nanoseconds
        tps = eval_count / eval_duration * 1e9 if eval_duration else 0.0
        result["tokens_per_sec"] = round(tps, 1)
        logger.info("Калибровка: %.1f ток/с, num_ctx=%d", tps, profile.num_ctx)
    except Exception as exc:
        logger.warning("Калибровка не удалась: %s", exc)
    return result


def format_hw_summary(hw: HardwareInfo, profile: Profile, tps: float = 0.0) -> str:
    """Форматируем строку для UI: 'RTX 3060 12 ГБ, 16 ГБ ОЗУ — ≈ 90 ток/с'"""
    parts = []
    if hw.gpu.is_discrete:
        vram_gb = hw.gpu.vram_total_mb / 1024
        parts.append(f"{hw.gpu.name} {vram_gb:.0f} ГБ")
    ram_gb = hw.ram_total_mb / 1024
    parts.append(f"{ram_gb:.0f} ГБ ОЗУ")
    summary = ", ".join(parts)
    if tps > 0:
        summary += f" — ≈ {tps:.0f} ток/с"
    return summary
