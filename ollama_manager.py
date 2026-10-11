"""
ollama_manager.py — поиск/установка/запуск Ollama, проверка и загрузка модели.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Callable, Optional

import httpx
import psutil

import config as cfg_module

logger = logging.getLogger(__name__)

MIN_OLLAMA_VERSION = "0.12.7"
OLLAMA_STARTUP_TIMEOUT = 15  # секунд
OLLAMA_MAX_RESTARTS = 3

# ─── Версии ───────────────────────────────────────────────────────────────────

def _parse_version(v: str) -> tuple[int, ...]:
    """Парсим строку версии вида '0.12.7' в кортеж (0, 12, 7)."""
    parts = re.findall(r"\d+", v)
    return tuple(int(x) for x in parts[:3])


def version_ok(version_str: str) -> bool:
    """Проверяем, что версия >= MIN_OLLAMA_VERSION."""
    try:
        return _parse_version(version_str) >= _parse_version(MIN_OLLAMA_VERSION)
    except Exception:
        return False


# ─── Поиск Ollama ─────────────────────────────────────────────────────────────

def _query_server_version(port: int = 11434, timeout: float = 1.0) -> Optional[str]:
    """GET /api/version → строка версии или None."""
    try:
        resp = httpx.get(f"http://127.0.0.1:{port}/api/version", timeout=timeout)
        resp.raise_for_status()
        return resp.json().get("version", "")
    except Exception:
        return None


def _find_ollama_exe() -> Optional[Path]:
    """Ищем ollama.exe в runtime/, PATH и стандартных местах."""
    candidates = [
        cfg_module.RUNTIME_DIR / "ollama.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
    ]
    # PATH
    in_path = shutil.which("ollama")
    if in_path:
        candidates.insert(0, Path(in_path))

    for c in candidates:
        if c.exists():
            return c
    return None


def _get_ollama_exe_version(exe: Path) -> Optional[str]:
    """Запускаем `ollama --version`, читаем строку."""
    try:
        out = subprocess.check_output(
            [str(exe), "--version"],
            timeout=5,
            stderr=subprocess.STDOUT,
        ).decode(errors="replace")
        m = re.search(r"(\d+\.\d+\.\d+)", out)
        return m.group(1) if m else None
    except Exception:
        return None


# ─── Скачивание portable Ollama ───────────────────────────────────────────────

def _get_download_url() -> tuple[str, str]:
    """
    Запрашиваем GitHub API для latest release, выбираем нужный ассет.
    Возвращает (url, asset_name).
    """
    try:
        resp = httpx.get(
            "https://api.github.com/repos/ollama/ollama/releases/latest",
            timeout=15,
            headers={"Accept": "application/vnd.github+json"},
        )
        resp.raise_for_status()
        data = resp.json()
        assets = data.get("assets", [])
        # Ищем ollama-windows-amd64*.zip
        for asset in assets:
            name = asset.get("name", "")
            if re.match(r"ollama-windows-amd64.*\.zip", name):
                return asset["browser_download_url"], name
    except Exception as exc:
        raise RuntimeError(f"Не удалось получить информацию о релизе: {exc}") from exc
    raise RuntimeError("Ассет ollama-windows-amd64*.zip не найден в последнем релизе.")


def _check_free_space(path: Path, required_gb: float = 6.0) -> bool:
    """Проверяем наличие свободного места на диске."""
    try:
        stat = shutil.disk_usage(str(path))
        return stat.free >= required_gb * 1024 ** 3
    except Exception:
        return True  # не блокируем при ошибке


def download_ollama(
    progress_callback: Callable[[str, float], None] | None = None
) -> Path:
    """
    Скачиваем и распаковываем portable Ollama в runtime/ollama/.
    progress_callback(status_text, fraction_0_1)
    """
    if not _check_free_space(cfg_module.RUNTIME_DIR.parent, 6.0):
        raise RuntimeError("Недостаточно места на диске (нужно минимум 6 ГБ).")

    if progress_callback:
        progress_callback("Запрашиваем информацию о релизе…", 0.0)

    url, asset_name = _get_download_url()
    zip_path = cfg_module.RUNTIME_DIR / asset_name

    if progress_callback:
        progress_callback(f"Скачиваем {asset_name}…", 0.02)

    cfg_module.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    # Поддержка докачки через Range
    downloaded = zip_path.stat().st_size if zip_path.exists() else 0
    headers = {"Range": f"bytes={downloaded}-"} if downloaded > 0 else {}

    try:
        with httpx.stream("GET", url, headers=headers, timeout=300,
                          follow_redirects=True) as resp:
            if resp.status_code == 416:
                # Уже скачан полностью
                pass
            else:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0)) + downloaded
                with open(zip_path, "ab") as f:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total and progress_callback:
                            frac = min(0.8, downloaded / total)
                            mb = downloaded / 1024 / 1024
                            progress_callback(f"Скачивание… {mb:.0f} МБ", frac)
    except httpx.RequestError as exc:
        raise RuntimeError(f"Ошибка сети при скачивании: {exc}") from exc

    if progress_callback:
        progress_callback("Распаковываем…", 0.85)

    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(cfg_module.RUNTIME_DIR)

    zip_path.unlink(missing_ok=True)

    exe = cfg_module.RUNTIME_DIR / "ollama.exe"
    if not exe.exists():
        raise RuntimeError("ollama.exe не найден после распаковки.")

    if progress_callback:
        progress_callback("Ollama установлена", 1.0)

    return exe


# ─── Запуск собственного сервера ─────────────────────────────────────────────

_server_proc: Optional[subprocess.Popen] = None


def start_server(
    exe: Path,
    port: int,
    models_dir: Path,
    server_env: dict[str, str] | None = None,
) -> bool:
    """
    Запускаем `ollama serve` в фоне без консольного окна.
    Ждём готовности до OLLAMA_STARTUP_TIMEOUT секунд.
    Возвращает True при успехе.
    """
    global _server_proc

    env = os.environ.copy()
    env["OLLAMA_HOST"] = f"127.0.0.1:{port}"
    env["OLLAMA_MODELS"] = str(models_dir)
    if server_env:
        env.update(server_env)

    CREATE_NO_WINDOW = 0x08000000
    try:
        _server_proc = subprocess.Popen(
            [str(exe), "serve"],
            env=env,
            creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.error("Не удалось запустить ollama serve: %s", exc)
        return False

    # Ждём готовности
    deadline = time.time() + OLLAMA_STARTUP_TIMEOUT
    while time.time() < deadline:
        v = _query_server_version(port, timeout=0.5)
        if v is not None:
            logger.info("Ollama запущена на порту %d, версия %s", port, v)
            return True
        time.sleep(0.3)

    logger.error("Ollama не ответила за %d секунд", OLLAMA_STARTUP_TIMEOUT)
    return False


def stop_server() -> None:
    """Останавливаем собственный сервер Ollama (включая дочерние ollama runner)."""
    global _server_proc
    if _server_proc is None:
        return
    try:
        parent = psutil.Process(_server_proc.pid)
        for child in parent.children(recursive=True):
            try:
                child.terminate()
            except Exception:
                pass
        parent.terminate()
        parent.wait(timeout=5)
    except Exception as exc:
        logger.warning("Ошибка при остановке Ollama: %s", exc)
    finally:
        _server_proc = None


# ─── Проверка и загрузка модели ───────────────────────────────────────────────

def list_models(port: int = 11434) -> list[dict]:
    """GET /api/tags → список моделей."""
    try:
        resp = httpx.get(f"http://127.0.0.1:{port}/api/tags", timeout=5)
        resp.raise_for_status()
        return resp.json().get("models", [])
    except Exception as exc:
        logger.warning("Не удалось получить список моделей: %s", exc)
        return []


def model_exists(model: str, port: int = 11434) -> bool:
    """Проверяем наличие модели в списке."""
    models = list_models(port)
    return any(m.get("name") == model or m.get("name", "").startswith(model.split(":")[0])
               for m in models)


def pull_model(
    model: str,
    port: int = 11434,
    progress_callback: Callable[[str, float], None] | None = None,
) -> bool:
    """
    POST /api/pull со стримом. Прогресс передаётся через callback.
    Ollama сама докачивает прерванную загрузку.
    """
    try:
        with httpx.stream(
            "POST",
            f"http://127.0.0.1:{port}/api/pull",
            json={"name": model, "stream": True},
            timeout=3600,
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue
                status = data.get("status", "")
                completed = data.get("completed", 0)
                total = data.get("total", 0)
                frac = (completed / total) if total > 0 else 0.0
                if progress_callback:
                    progress_callback(status, frac)
                if status == "success":
                    return True
    except Exception as exc:
        logger.error("Ошибка загрузки модели %s: %s", model, exc)
        return False
    return True


def get_capabilities(model: str, port: int = 11434) -> dict:
    """POST /api/show → capabilities (vision, tools, thinking)."""
    try:
        resp = httpx.post(
            f"http://127.0.0.1:{port}/api/show",
            json={"name": model},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        caps_raw = data.get("capabilities", [])
        return {
            "vision": "vision" in caps_raw,
            "tools": "tools" in caps_raw,
            "thinking": "thinking" in caps_raw,
        }
    except Exception as exc:
        logger.warning("Не удалось получить capabilities: %s", exc)
        return {"vision": False, "tools": False, "thinking": False}


def import_gguf(gguf_path: str, model_name: str, port: int = 11434) -> bool:
    """Импортируем .gguf: создаём Modelfile и вызываем /api/create."""
    modelfile = f"FROM {gguf_path}\n"
    try:
        resp = httpx.post(
            f"http://127.0.0.1:{port}/api/create",
            json={"name": model_name, "modelfile": modelfile},
            timeout=300,
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error("Ошибка импорта GGUF: %s", exc)
        return False


def delete_model(model: str, port: int = 11434) -> bool:
    """DELETE через /api/delete."""
    try:
        resp = httpx.request(
            "DELETE",
            f"http://127.0.0.1:{port}/api/delete",
            json={"name": model},
            timeout=10,
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error("Ошибка удаления модели: %s", exc)
        return False


# ─── Главная функция первого запуска ─────────────────────────────────────────

class SetupState:
    """Состояние установки для передачи прогресса в UI."""
    def __init__(self):
        self.steps = [
            {"id": "server", "label": "Проверка Ollama", "status": "pending"},
            {"id": "model", "label": "Загрузка модели", "status": "pending"},
            {"id": "capabilities", "label": "Определение возможностей", "status": "pending"},
            {"id": "hardware", "label": "Настройка под железо", "status": "pending"},
        ]
        self.error: Optional[str] = None
        self.done = False

    def set_step(self, step_id: str, status: str, label: str | None = None):
        for s in self.steps:
            if s["id"] == step_id:
                s["status"] = status
                if label:
                    s["label"] = label


def run_setup(
    app_cfg: dict,
    on_progress: Callable[[SetupState], None] | None = None,
    on_done: Callable[[dict], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> bool:
    """
    Полный сценарий первого запуска (вызывать в потоке).
    Возвращает True при успехе.
    """
    state = SetupState()

    def progress():
        if on_progress:
            on_progress(state)

    port = app_cfg.get("ollama_port", 11434)
    model = app_cfg.get("model", "qwen3-vl:2b")

    # ── Шаг 1: поиск сервера ──────────────────────────────────────────────
    state.set_step("server", "running", "Проверка запущенного Ollama…")
    progress()

    server_mode = "none"
    exe_path: Optional[Path] = None

    existing_version = _query_server_version(port)
    if existing_version and version_ok(existing_version):
        server_mode = "external"
        logger.info("Внешний сервер Ollama %s обнаружен", existing_version)
    else:
        # Ищем exe
        exe_path = _find_ollama_exe()
        if exe_path:
            exe_ver = _get_ollama_exe_version(exe_path)
            if exe_ver and version_ok(exe_ver):
                server_mode = "own_found"
            else:
                exe_path = None  # Нужно скачать

        if exe_path is None:
            # Скачиваем
            state.set_step("server", "running", "Скачивание Ollama…")
            progress()
            try:
                exe_path = download_ollama(
                    lambda s, f: (
                        state.set_step("server", "running", s),
                        progress(),
                    )
                )
                server_mode = "own_downloaded"
            except Exception as exc:
                err = str(exc)
                state.set_step("server", "error", f"Ошибка: {err}")
                state.error = err
                progress()
                if on_error:
                    on_error(err)
                return False

        # Запускаем собственный сервер
        state.set_step("server", "running", "Запуск Ollama…")
        progress()

        # Если стандартный порт занят — пробуем 11500
        if existing_version and not version_ok(existing_version):
            port = 11500
            app_cfg["ollama_port"] = port

        from hardware import choose_profile, detect
        hw = detect()
        profile = choose_profile(hw)

        ok = start_server(exe_path, port, cfg_module.MODELS_DIR, profile.server_env)
        if not ok:
            err = "Не удалось запустить Ollama."
            state.set_step("server", "error", err)
            state.error = err
            progress()
            if on_error:
                on_error(err)
            return False

        server_mode = "own"

    app_cfg["server_mode"] = server_mode
    state.set_step("server", "done", "Ollama готова")
    progress()

    # ── Шаг 2: проверка/загрузка модели ─────────────────────────────────
    state.set_step("model", "running", f"Проверка модели {model}…")
    progress()

    if not model_exists(model, port):
        state.set_step("model", "running", f"Загрузка {model}…")
        progress()

        def on_pull_progress(status: str, frac: float):
            state.set_step("model", "running", status)
            progress()

        ok = pull_model(model, port, on_pull_progress)
        if not ok:
            err = f"Не удалось загрузить модель {model}."
            state.set_step("model", "error", err)
            state.error = err
            progress()
            if on_error:
                on_error(err)
            return False

    state.set_step("model", "done", f"Модель {model} готова")
    progress()

    # ── Шаг 3: capabilities ───────────────────────────────────────────────
    state.set_step("capabilities", "running", "Определение возможностей модели…")
    progress()

    caps = get_capabilities(model, port)
    app_cfg["capabilities"] = caps
    state.set_step("capabilities", "done",
                   f"Vision: {'✓' if caps['vision'] else '—'}, "
                   f"Tools: {'✓' if caps['tools'] else '—'}, "
                   f"Think: {'✓' if caps['thinking'] else '—'}")
    progress()

    # ── Шаг 4: железо ────────────────────────────────────────────────────
    state.set_step("hardware", "running", "Автонастройка под железо…")
    progress()

    from hardware import choose_profile, detect, fingerprint, format_hw_summary
    hw = detect()
    fp = fingerprint(hw)
    old_fp = app_cfg.get("hardware", {}).get("fingerprint")

    if app_cfg.get("auto_hardware", True) and (
        not app_cfg.get("profile") or old_fp != fp
    ):
        profile = choose_profile(hw)
        app_cfg["profile"] = profile.to_dict()
        app_cfg["num_ctx"] = profile.num_ctx
        hw_data = {k: v for k, v in hw.__dict__.items()} if hasattr(hw, "__dict__") else {}
        app_cfg["hardware"] = {"fingerprint": fp, **hw_data}

    state.set_step("hardware", "done", "Готово")
    state.done = True
    progress()

    cfg_module.save(app_cfg)

    if on_done:
        on_done(app_cfg)
    return True
