"""
env_check.py — Проверка окружения, зависимостей и диагностика (Doctor).
Позволяет выявить проблемы до тихого падения при скрытом запуске (pythonw).
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import NamedTuple

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

MIN_PYTHON_VERSION = (3, 11)

REQUIRED_MODULES: list[tuple[str, str]] = [
    ("psutil", "psutil"),
    ("webview", "pywebview"),
    ("pystray", "pystray"),
    ("PIL", "Pillow"),
    ("win32api", "pywin32"),
    ("httpx", "httpx"),
    ("ollama", "ollama"),
    ("pydantic", "pydantic"),
    ("send2trash", "send2trash"),
]

OPTIONAL_MODULES: list[tuple[str, str]] = [
    ("mcp", "mcp (поддержка внешних MCP-серверов)"),
    ("pytest", "pytest (запуск автотестов)"),
    ("PyInstaller", "pyinstaller (сборка .exe)"),
]


class EnvCheckResult(NamedTuple):
    ok: bool
    python_ok: bool
    python_version: str
    missing_required: list[str]
    missing_optional: list[str]
    message: str


def check_environment() -> EnvCheckResult:
    """
    Проверяет версию Python и наличие необходимых модулей без тяжелого импорта.
    """
    v = sys.version_info
    major = getattr(v, "major", v[0])
    minor = getattr(v, "minor", v[1])
    micro = getattr(v, "micro", v[2] if len(v) > 2 else 0)
    python_str = f"{major}.{minor}.{micro}"
    python_ok = (major, minor) >= MIN_PYTHON_VERSION

    missing_req: list[str] = []
    for mod_name, pkg_name in REQUIRED_MODULES:
        try:
            if importlib.util.find_spec(mod_name) is None:
                missing_req.append(pkg_name)
        except Exception:
            missing_req.append(pkg_name)

    missing_opt: list[str] = []
    for mod_name, pkg_name in OPTIONAL_MODULES:
        try:
            if importlib.util.find_spec(mod_name) is None:
                missing_opt.append(pkg_name)
        except Exception:
            missing_opt.append(pkg_name)

    ok = python_ok and len(missing_req) == 0

    if not python_ok:
        msg = (
            f"Несовместимая версия Python: {python_str}. "
            f"Требуется Python >= {MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}"
        )
    elif missing_req:
        msg = (
            f"Отсутствуют обязательные зависимости: {', '.join(missing_req)}. "
            f"Выполните: pip install -r requirements.txt"
        )
    else:
        msg = f"Окружение корректно (Python {python_str})"

    return EnvCheckResult(
        ok=ok,
        python_ok=python_ok,
        python_version=python_str,
        missing_required=missing_req,
        missing_optional=missing_opt,
        message=msg,
    )


def log_startup_error(log_dir: Path, error_text: str) -> Path:
    """Записывает критическую ошибку старта в log_dir / startup_error.log."""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        err_file = log_dir / "startup_error.log"
        with open(err_file, "a", encoding="utf-8") as f:
            from datetime import datetime
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"[{now}] {error_text}\n")
        return err_file
    except Exception:
        return log_dir / "startup_error.log"


def show_fatal_error_dialog(title: str, message: str) -> None:
    """Отображает системное диалоговое окно ошибки Windows, если нет консоли."""
    # Выводим в stderr если он доступен
    try:
        if sys.stderr:
            sys.stderr.write(f"[{title}] {message}\n")
    except Exception:
        pass

    # На Windows показываем MessageBoxW
    if sys.platform == "win32":
        try:
            import ctypes
            # MB_OK = 0x0, MB_ICONERROR = 0x10, MB_SYSTEMMODAL = 0x1000
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10 | 0x1000)
        except Exception:
            pass


def run_doctor(app_dir: Path | None = None) -> int:
    """
    Диагностический режим (--doctor):
    Проверяет Python, зависимости, WebView2, Ollama и контекстное меню.
    """
    if app_dir is None:
        app_dir = Path(__file__).resolve().parent

    print("======================================================")
    print("           ContextAI — Диагностика системы           ")
    print("======================================================")
    print(f"Каталог проекта: {app_dir}")
    print(f"Интерпретатор:   {sys.executable}")
    print()

    # 1. Python и библиотеки
    res = check_environment()
    status_py = "[OK]" if res.python_ok else "[FAIL]"
    print(f"{status_py} Версия Python: {res.python_version} (требуется >= {MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]})")

    if res.missing_required:
        print(f"[FAIL] Не найдены обязательные пакеты: {', '.join(res.missing_required)}")
        print(f"       Команда для установки: pip install -r requirements.txt")
    else:
        print("[OK] Все обязательные пакеты установлены")

    if res.missing_optional:
        print(f"[INFO] Не установлены дополнительные пакеты: {', '.join(res.missing_optional)}")
    else:
        print("[OK] Дополнительные пакеты установлены")

    # 2. WebView2 Runtime
    wv2_ok = False
    try:
        if sys.platform == "win32":
            import winreg
            # Проверяем пути регистрации WebView2
            paths_to_check = [
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-9447-4EC8-854B-4E390A703043}"),
                (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-9447-4EC8-854B-4E390A703043}"),
            ]
            for root, kpath in paths_to_check:
                try:
                    with winreg.OpenKey(root, kpath) as k:
                        val, _ = winreg.QueryValueEx(k, "pv")
                        if val:
                            wv2_ok = True
                            print(f"[OK] WebView2 Runtime найден (версия {val})")
                            break
                except FileNotFoundError:
                    pass
        if not wv2_ok:
            print("[WARN] WebView2 Runtime не обнаружен в стандартных ключах EdgeUpdate (pywebview может использовать системный движок)")
    except Exception as exc:
        print(f"[WARN] Ошибка проверки WebView2: {exc}")

    # 3. Сервер Ollama
    try:
        import urllib.request
        req = urllib.request.Request("http://127.0.0.1:11434/api/version", headers={"User-Agent": "ContextAI-Doctor"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            print(f"[OK] Сервер Ollama активен на 127.0.0.1:11434 (версия: {data.get('version', 'неизвестно')})")
    except Exception:
        print("[WARN] Сервер Ollama не отвечает на 127.0.0.1:11434 (будет запущен автоматически при необходимости)")

    # 4. Контекстное меню Проводника
    try:
        import context_menu
        print()
        context_menu.status()
    except Exception as exc:
        print(f"[WARN] Ошибка проверки контекстного меню: {exc}")

    print()
    if res.ok:
        print("[ИТОГ] Окружение готово к запуску ContextAI.")
        return 0
    else:
        print("[ИТОГ] Обнаружены критические проблемы! ContextAI не сможет запуститься.")
        print(f"       Причина: {res.message}")
        return 1


if __name__ == "__main__":
    if "--check" in sys.argv:
        res = check_environment()
        sys.exit(0 if res.ok else 1)
    sys.exit(run_doctor())
