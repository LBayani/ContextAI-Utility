"""
tools.py — встроенные инструменты агента.
Каждый инструмент проходит check_path() для защиты путей.
Подтверждения реализованы в исполнителе (не в модели).
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Callable

import send2trash

import config as cfg

logger = logging.getLogger(__name__)

# ─── Запрещённые системные пути (всегда, независимо от настроек) ────────────
_SYSTEM_DENY = [
    "C:\\Windows",
    "C:\\Program Files",
    "C:\\Program Files (x86)",
    os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), ""),
]

# ─── check_path ──────────────────────────────────────────────────────────────


class PathDeniedError(Exception):
    """Путь не прошёл проверку безопасности."""


def check_path(path: str, whitelist: list[str] | None = None) -> Path:
    """
    Проверяет путь:
    1. Нормализует (os.path.realpath, раскрывает .. и симлинки).
    2. Запрещает UNC (\\server\share) и device paths (\\?\, \\.\).
    3. Проверяет, что путь находится внутри белого списка.
    4. Проверяет отсутствие в системных запрещённых путях.
    Возвращает нормализованный Path или бросает PathDeniedError.
    """
    # Запрет UNC и device paths
    if re.match(r"^\\\\", path):
        raise PathDeniedError(f"UNC/device paths запрещены: {path!r}")

    normalized = Path(os.path.realpath(path))
    normalized_str = str(normalized).lower()

    # Проверка системных запрещённых путей
    for denied in _SYSTEM_DENY:
        if normalized_str.startswith(denied.lower()):
            raise PathDeniedError(f"Системный путь запрещён: {normalized}")

    # Проверка белого списка
    if whitelist:
        allowed = any(
            normalized_str.startswith(str(Path(os.path.realpath(w))).lower())
            for w in whitelist
        )
        if not allowed:
            raise PathDeniedError(
                f"Путь {normalized} не входит в разрешённый список."
            )

    return normalized


# ─── Реестр инструментов ─────────────────────────────────────────────────────

# Словарь: имя -> (функция, needs_confirmation, is_destructive)
_REGISTRY: dict[str, tuple[Callable, bool, bool]] = {}


def register(name: str, needs_confirm: bool = False, destructive: bool = False):
    """Декоратор для регистрации инструмента."""
    def decorator(fn: Callable) -> Callable:
        _REGISTRY[name] = (fn, needs_confirm, destructive)
        return fn
    return decorator


def get_schema() -> list[dict]:
    """Возвращает схемы всех зарегистрированных инструментов для Ollama."""
    import inspect
    schemas = []
    for name, (fn, _, _) in _REGISTRY.items():
        sig = inspect.signature(fn)
        props = {}
        required = []
        for param_name, param in sig.parameters.items():
            if param_name in ("cfg_ref",):
                continue
            ann = param.annotation
            if ann == inspect.Parameter.empty:
                ptype = "string"
            elif ann == int:
                ptype = "integer"
            elif ann == float:
                ptype = "number"
            elif ann == bool:
                ptype = "boolean"
            elif ann == list:
                ptype = "array"
            else:
                ptype = "string"
            props[param_name] = {"type": ptype}
            if param.default == inspect.Parameter.empty:
                required.append(param_name)
        schemas.append({
            "type": "function",
            "function": {
                "name": name,
                "description": (fn.__doc__ or "").strip(),
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                },
            },
        })
    return schemas


class ToolResult:
    def __init__(self, ok: bool, data: Any, needs_confirm: bool = False,
                 confirm_message: str = ""):
        self.ok = ok
        self.data = data
        self.needs_confirm = needs_confirm
        self.confirm_message = confirm_message

    def to_dict(self) -> dict:
        return {"ok": self.ok, "data": self.data}


# ─── Встроенные инструменты ──────────────────────────────────────────────────

@register("list_dir")
def list_dir(path: str, cfg_ref: dict | None = None) -> ToolResult:
    """Перечисляет файлы и папки в указанной директории."""
    wl = (cfg_ref or {}).get("whitelist_roots")
    try:
        p = check_path(path, wl)
        if not p.is_dir():
            return ToolResult(False, f"Не директория: {p}")
        items = []
        for entry in sorted(p.iterdir()):
            kind = "dir" if entry.is_dir() else "file"
            size = entry.stat().st_size if entry.is_file() else 0
            items.append({"name": entry.name, "type": kind, "size": size})
        return ToolResult(True, items)
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        logger.error("list_dir error: %s", exc)
        return ToolResult(False, str(exc))


@register("read_text_file")
def read_text_file(path: str, max_chars: int = 8000,
                   cfg_ref: dict | None = None) -> ToolResult:
    """Читает содержимое текстового файла (до max_chars символов)."""
    wl = (cfg_ref or {}).get("whitelist_roots")
    try:
        p = check_path(path, wl)
        if not p.is_file():
            return ToolResult(False, f"Файл не найден: {p}")
        text = p.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > max_chars
        return ToolResult(True, {
            "content": text[:max_chars],
            "truncated": truncated,
            "total_chars": len(text),
        })
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        logger.error("read_text_file error: %s", exc)
        return ToolResult(False, str(exc))


@register("file_info")
def file_info(path: str, cfg_ref: dict | None = None) -> ToolResult:
    """Возвращает метаданные файла или папки."""
    wl = (cfg_ref or {}).get("whitelist_roots")
    try:
        p = check_path(path, wl)
        stat = p.stat()
        return ToolResult(True, {
            "path": str(p),
            "exists": p.exists(),
            "is_dir": p.is_dir(),
            "is_file": p.is_file(),
            "size": stat.st_size if p.is_file() else 0,
            "modified": stat.st_mtime,
        })
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        return ToolResult(False, str(exc))


@register("search_files")
def search_files(root: str, pattern: str,
                 cfg_ref: dict | None = None) -> ToolResult:
    """Ищет файлы по glob-паттерну в указанной директории."""
    wl = (cfg_ref or {}).get("whitelist_roots")
    try:
        r = check_path(root, wl)
        if not r.is_dir():
            return ToolResult(False, f"Не директория: {r}")
        found = [str(p) for p in r.rglob(pattern)][:50]
        return ToolResult(True, {"matches": found, "count": len(found)})
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        return ToolResult(False, str(exc))


@register("move_file", needs_confirm=True)
def move_file(src: str, dst: str, cfg_ref: dict | None = None) -> ToolResult:
    """Перемещает или переименовывает файл/папку."""
    app_cfg = cfg_ref or {}
    if not app_cfg.get("tools_modify_enabled", False):
        return ToolResult(False, "Инструменты изменения файлов отключены в настройках.")
    wl = app_cfg.get("whitelist_roots")
    try:
        s = check_path(src, wl)
        d = check_path(dst, wl)
        import shutil
        shutil.move(str(s), str(d))
        return ToolResult(True, f"Перемещено: {s} → {d}")
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        logger.error("move_file error: %s", exc)
        return ToolResult(False, str(exc))


@register("delete_to_recycle_bin", needs_confirm=True, destructive=True)
def delete_to_recycle_bin(paths: list, cfg_ref: dict | None = None) -> ToolResult:
    """Перемещает файлы/папки в Корзину (без возможности обойти подтверждение)."""
    app_cfg = cfg_ref or {}
    if not app_cfg.get("tools_modify_enabled", False):
        return ToolResult(False, "Инструменты изменения файлов отключены в настройках.")
    wl = app_cfg.get("whitelist_roots")
    checked = []
    for p in paths:
        try:
            checked.append(check_path(str(p), wl))
        except PathDeniedError as exc:
            return ToolResult(False, str(exc))
    confirm_msg = "Будут перемещены в Корзину:\n" + "\n".join(str(p) for p in checked)
    # Реальное удаление происходит только после подтверждения пользователем (в agent.py)
    return ToolResult(True, {"paths": [str(p) for p in checked]},
                      needs_confirm=True, confirm_message=confirm_msg)


@register("open_path", needs_confirm=True)
def open_path(path: str, cfg_ref: dict | None = None) -> ToolResult:
    """Открывает файл или папку в стандартном приложении Windows."""
    wl = (cfg_ref or {}).get("whitelist_roots")
    try:
        p = check_path(path, wl)
        import subprocess
        subprocess.Popen(["explorer", str(p)], shell=False)
        return ToolResult(True, f"Открыто: {p}")
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        return ToolResult(False, str(exc))


# ─── Исполнитель инструментов ─────────────────────────────────────────────────

def execute_tool(
    name: str,
    arguments: dict,
    app_cfg: dict,
    confirm_callback: Callable[[str], bool] | None = None,
) -> dict:
    """
    Исполняет инструмент по имени. confirm_callback вызывается для деструктивных
    действий и должен вернуть True, если пользователь подтвердил.
    """
    if name not in _REGISTRY:
        return {"ok": False, "data": f"Инструмент не найден: {name!r}"}

    fn, needs_confirm, is_destructive = _REGISTRY[name]

    # Валидируем аргументы (базово — проверяем типы через inspect)
    import inspect
    sig = inspect.signature(fn)
    validated = {}
    for param_name, param in sig.parameters.items():
        if param_name == "cfg_ref":
            continue
        if param_name in arguments:
            validated[param_name] = arguments[param_name]
        elif param.default == inspect.Parameter.empty:
            return {"ok": False, "data": f"Отсутствует обязательный аргумент: {param_name!r}"}

    try:
        result: ToolResult = fn(**validated, cfg_ref=app_cfg)
    except Exception as exc:
        logger.error("Ошибка инструмента %s: %s", name, exc)
        return {"ok": False, "data": str(exc)}

    # Обрабатываем подтверждение
    if result.needs_confirm and confirm_callback:
        if not confirm_callback(result.confirm_message):
            return {"ok": False, "data": "Действие отменено пользователем."}
        # Выполняем реальное деструктивное действие после подтверждения
        if name == "delete_to_recycle_bin":
            try:
                for p in result.data["paths"]:
                    send2trash.send2trash(p)
                return {"ok": True, "data": f"Удалено в Корзину: {result.data['paths']}"}
            except Exception as exc:
                return {"ok": False, "data": f"Ошибка удаления: {exc}"}

    return result.to_dict()
