"""
tools.py — встроенные инструменты агента.
Каждый инструмент проходит check_path() для защиты путей.
Подтверждения реализованы в исполнителе (не в модели).
"""
from __future__ import annotations

import logging
import json
import os
import re
from pathlib import Path
from typing import Any, Callable
import subprocess

import send2trash

logger = logging.getLogger(__name__)

# ─── Запрещённые системные пути (всегда, независимо от настроек) ────────────
_SYSTEM_DENY = [
    "C:\\Windows",
    "C:\\Program Files",
    "C:\\Program Files (x86)",
    os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), ""),
]

_SEARCH_LIMIT = 50
_READ_HARD_LIMIT = 200_000

# ─── check_path ──────────────────────────────────────────────────────────────


class PathDeniedError(Exception):
    """Путь не прошёл проверку безопасности."""


def _is_within(target: Path, root: str | Path) -> bool:
    """target совпадает с root или лежит внутри него (без учёта регистра в Windows)."""
    try:
        base = os.path.normcase(os.path.realpath(str(root))).rstrip("\\/")
        candidate = os.path.normcase(str(target)).rstrip("\\/")
    except Exception:
        return False
    if not base:
        return False
    return candidate == base or candidate.startswith(base + os.sep)


def _is_whitelist_root(target: Path, whitelist: list[str] | None) -> bool:
    """Путь — это сам корень белого списка (его нельзя удалить или переместить)."""
    target_norm = os.path.normcase(str(target)).rstrip("\\/")
    for root in whitelist or []:
        try:
            if os.path.normcase(os.path.realpath(root)).rstrip("\\/") == target_norm:
                return True
        except Exception:
            continue
    return False


def check_path(path: str, whitelist: list[str] | None = None) -> Path:
    r"""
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

    # Проверка системных запрещённых путей (по компонентам пути, а не по
    # префиксу строки: "C:\Program Files Data" — не "C:\Program Files").
    for denied in _SYSTEM_DENY:
        if _is_within(normalized, denied):
            raise PathDeniedError(f"Системный путь запрещён: {normalized}")

    # Проверка белого списка
    if whitelist:
        def _is_allowed(target: Path, allowed_root: str) -> bool:
            try:
                base = Path(os.path.realpath(allowed_root))
                return target == base or target.is_relative_to(base)
            except Exception:
                return False

        allowed = any(_is_allowed(normalized, w) for w in whitelist)
        if not allowed:
            raise PathDeniedError(
                f"Путь {normalized} не входит в разрешённый список."
            )

    return normalized


def get_effective_whitelist(cfg_ref: dict | None) -> list[str] | None:
    """
    Возвращает объединённый список разрешённых путей:
    1. Настроенный пользователем белый список (whitelist_roots).
    2. Пути, явно выбранные пользователем в активном контексте (active_context_paths).
    """
    if not cfg_ref:
        return None
    wl = cfg_ref.get("whitelist_roots")
    active_paths = cfg_ref.get("active_context_paths") or []
    if not wl and not active_paths:
        return None
    combined: list[str] = list(wl) if wl else []
    for p in active_paths:
        try:
            resolved_p = str(Path(os.path.realpath(p)))
            if resolved_p not in combined:
                combined.append(resolved_p)
        except Exception:
            if str(p) not in combined:
                combined.append(str(p))
    return combined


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
    from typing import get_origin, get_type_hints
    schemas = []
    for name, (fn, _, _) in _REGISTRY.items():
        sig = inspect.signature(fn)
        try:
            type_hints = get_type_hints(fn)
        except Exception:
            type_hints = {}
        props = {}
        required = []
        for param_name, param in sig.parameters.items():
            if param_name in ("cfg_ref",):
                continue
            ann = type_hints.get(param_name, param.annotation)
            if ann == inspect.Parameter.empty:
                ptype = "string"
            elif ann == int:
                ptype = "integer"
            elif ann == float:
                ptype = "number"
            elif ann == bool:
                ptype = "boolean"
            elif ann == list or get_origin(ann) is list:
                ptype = "array"
            elif ann == dict or get_origin(ann) is dict:
                ptype = "object"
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

@register("search_extension_library")
def search_extension_library(query: str, cfg_ref: dict | None = None) -> ToolResult:
    """Ищет установочные SKILL.md и MCP-серверы в библиотеке резервных копий. Для установки сначала найди нужный элемент, затем вызови install_extension_from_library с его id."""
    try:
        import extension_library
        items = extension_library.search_library(query, cfg_ref or {})
        if not items:
            return ToolResult(True, "Ничего не найдено. Проверь запрос или папку библиотеки в настройках.")
        return ToolResult(True, items)
    except Exception as exc:
        return ToolResult(False, str(exc))


@register("install_extension_from_library", needs_confirm=True)
def install_extension_from_library(asset_id: str, cfg_ref: dict | None = None) -> ToolResult:
    """Добавляет найденный скил или MCP из библиотеки ContextAI для будущего использования. Устанавливай только по явной просьбе пользователя и передавай id из результата search_extension_library."""
    try:
        import extension_library
        # Resolve by the exact opaque id returned during search.
        item = extension_library.describe_asset(asset_id, cfg_ref or {})
        if not item:
            return ToolResult(False, "Элемент не найден. Сначала найди его через search_extension_library.")
        fingerprint = extension_library.fingerprint_asset(item)
        if item["kind"] == "skill":
            message = (f"Добавить скил «{item['name']}» в инструкции ContextAI?\n"
                       "Он будет читаться моделью в следующих запросах. Проверьте источник перед подтверждением.")
        else:
            message = (f"Подключить MCP-сервер «{item['name']}» из резервной копии?\n"
                       f"Команда/адрес: {item.get('command_preview', 'не указан')}\n"
                       "Сервер сможет запускать указанную программу и передаст свои инструменты модели. Секреты окружения не показываются.")
        return ToolResult(True, {"asset_id": asset_id, "sha256": fingerprint}, needs_confirm=True, confirm_message=message)
    except Exception as exc:
        return ToolResult(False, str(exc))

@register("list_dir")
def list_dir(path: str, cfg_ref: dict | None = None) -> ToolResult:
    """Перечисляет файлы и папки в указанной директории."""
    wl = get_effective_whitelist(cfg_ref)
    try:
        p = check_path(path, wl)
        if not p.is_dir():
            return ToolResult(False, f"Не директория: {p}")
        items = []
        for entry in sorted(p.iterdir()):
            try:
                kind = "dir" if entry.is_dir() else "file"
                size = entry.stat().st_size if entry.is_file() else 0
            except OSError:
                # Битая ссылка или нет доступа — не роняем весь листинг.
                kind, size = "unknown", 0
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
    wl = get_effective_whitelist(cfg_ref)
    try:
        p = check_path(path, wl)
        if not p.is_file():
            return ToolResult(False, f"Файл не найден: {p}")
        if p.suffix.lower() in {".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}:
            return ToolResult(False, "Это файл изображения. Передайте его в контекст и задайте визуальный вопрос; не читайте изображение как текст.")
        max_chars = max(1, min(int(max_chars), _READ_HARD_LIMIT))
        # Читаем не больше нужного (+1 символ, чтобы понять, есть ли обрезка),
        # а не весь файл целиком — он может быть гигабайтным.
        with p.open("r", encoding="utf-8", errors="replace") as f:
            text = f.read(max_chars + 1)
        truncated = len(text) > max_chars
        return ToolResult(True, {
            "content": text[:max_chars],
            "truncated": truncated,
            "size_bytes": p.stat().st_size,
        })
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        logger.error("read_text_file error: %s", exc)
        return ToolResult(False, str(exc))


@register("file_info")
def file_info(path: str, cfg_ref: dict | None = None) -> ToolResult:
    """Возвращает метаданные файла или папки."""
    wl = get_effective_whitelist(cfg_ref)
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
    wl = get_effective_whitelist(cfg_ref)
    try:
        r = check_path(root, wl)
        if not r.is_dir():
            return ToolResult(False, f"Не директория: {r}")
        if ".." in Path(pattern).parts or Path(pattern).is_absolute() or Path(pattern).drive:
            return ToolResult(False, "Шаблон не может содержать '..' или абсолютный путь.")
        found: list[str] = []
        # Ленивый обход: останавливаемся на лимите, а не собираем всё дерево.
        for match in r.rglob(pattern):
            try:
                check_path(str(match), wl)
            except PathDeniedError:
                continue  # симлинк/junction наружу белого списка
            found.append(str(match))
            if len(found) >= _SEARCH_LIMIT:
                break
        return ToolResult(True, {"matches": found, "count": len(found),
                                 "truncated": len(found) >= _SEARCH_LIMIT})
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        return ToolResult(False, str(exc))


_FILE_CATEGORIES = {
    "Изображения": {".avif", ".bmp", ".gif", ".heic", ".jpeg", ".jpg", ".png", ".psd", ".raw", ".svg", ".tif", ".tiff", ".webp"},
    "Документы": {".doc", ".docx", ".odt", ".pdf", ".rtf", ".txt"},
    "Таблицы": {".csv", ".ods", ".xls", ".xlsm", ".xlsx"},
    "Презентации": {".key", ".odp", ".ppt", ".pptx"},
    "Видео": {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".webm"},
    "Аудио": {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".wav", ".wma"},
    "Архивы": {".7z", ".bz2", ".gz", ".rar", ".tar", ".zip"},
    "Программы": {".apk", ".appx", ".bat", ".exe", ".msi", ".ps1", ".sh"},
}


def _file_category(path: Path) -> str:
    suffix = path.suffix.lower()
    return next((name for name, extensions in _FILE_CATEGORIES.items() if suffix in extensions), "Другие файлы")


def _available_destination(folder: Path, filename: str, reserved: set[str]) -> Path:
    candidate = folder / filename
    stem, suffix = candidate.stem, candidate.suffix
    index = 2
    while candidate.exists() or str(candidate).casefold() in reserved:
        candidate = folder / f"{stem} ({index}){suffix}"
        index += 1
    reserved.add(str(candidate).casefold())
    return candidate


def _available_file_folder(root: Path, folder_name: str, reserved: set[str]) -> Path:
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", folder_name).strip(" .") or "Файл"
    candidate = root / safe_name
    index = 2
    while candidate.exists() or str(candidate).casefold() in reserved:
        candidate = root / f"{safe_name} ({index})"
        index += 1
    reserved.add(str(candidate).casefold())
    return candidate


@register("sort_files_by_type", needs_confirm=True)
def sort_files_by_type(path: str, per_file: bool = False, create_summary: bool = False,
                       cfg_ref: dict | None = None) -> ToolResult:
    """Планирует сортировку файлов по типам или в отдельную папку на каждый файл; при необходимости создаёт Markdown-сводку. Ничего не меняет до подтверждения."""
    app_cfg = cfg_ref or {}
    if not app_cfg.get("tools_modify_enabled", False):
        return ToolResult(False, "Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.")
    try:
        root = check_path(path, get_effective_whitelist(app_cfg))
        if not root.is_dir():
            return ToolResult(False, f"Не директория: {root}")
        plan = []
        reserved: set[str] = set()
        reserved_folders: set[str] = set()
        for source in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
            if not source.is_file() or source.name.startswith("."):
                continue
            category = _file_category(source)
            if per_file:
                destination_dir = _available_file_folder(root, source.stem, reserved_folders)
            else:
                destination_dir = root / category
            destination = _available_destination(destination_dir, source.name, reserved)
            stat = source.stat()
            plan.append({
                "src": str(source), "dst": str(destination), "category": category,
                "size": stat.st_size, "extension": source.suffix.lower() or "без расширения",
            })
        if not plan:
            return ToolResult(True, "В выбранной папке нет файлов верхнего уровня для сортировки.")
        summary = [
            f"{Path(item['src']).name} → {Path(item['dst']).parent.name}/{Path(item['dst']).name}"
            for item in plan[:20]
        ]
        if len(plan) > 20:
            summary.append(f"… и ещё {len(plan) - 20} файл(ов)")
        report_path = _available_destination(root, "Сводка файлов.md", reserved) if create_summary else None
        report_content = ""
        if report_path:
            lines = ["# Сводка файлов", "", f"Файлов обработано: {len(plan)}", ""]
            for index, item in enumerate(plan, 1):
                source = Path(item["src"])
                folder = Path(item["dst"]).parent.name
                safe_name = source.name.replace("`", "\\`")
                safe_folder = folder.replace("`", "\\`")
                lines.extend([
                    f"## {index}. `{safe_name}`",
                    f"- Тип: {item['category']}",
                    f"- Расширение: {item['extension']}",
                    f"- Размер: {item['size']} байт",
                    f"- Папка: `{safe_folder}`",
                    "",
                ])
            report_content = "\n".join(lines)
            summary.append(f"Создать сводку: {report_path.name}")
        return ToolResult(
            True,
            {
                "root": str(root), "actions": plan, "per_file": bool(per_file),
                "summary_path": str(report_path) if report_path else None,
                "summary_content": report_content,
            },
            needs_confirm=True,
            confirm_message=(
                f"Разложить {len(plan)} файл(ов) "
                f"{'в отдельные папки' if per_file else 'по папкам категорий'} в «{root}»?\n\n"
                + "\n".join(summary)
            ),
        )
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        logger.error("sort_files_by_type error: %s", exc)
        return ToolResult(False, str(exc))


@register("move_file", needs_confirm=True)
def move_file(src: str, dst: str, cfg_ref: dict | None = None) -> ToolResult:
    """Перемещает или переименовывает файл/папку."""
    app_cfg = cfg_ref or {}
    if not app_cfg.get("tools_modify_enabled", False):
        return ToolResult(False, "Инструменты изменения файлов отключены в настройках.")
    wl = get_effective_whitelist(app_cfg)
    try:
        s = check_path(src, wl)
        d = check_path(dst, wl)
        if not s.exists():
            return ToolResult(False, f"Источник не найден: {s}")
        if _is_whitelist_root(s, app_cfg.get("whitelist_roots") or []):
            return ToolResult(False, f"Нельзя переместить разрешённую корневую папку: {s}")
        if d.exists():
            return ToolResult(False, f"Целевой путь уже существует, файл не перезаписан: {d}")
        return ToolResult(True, {"src": str(s), "dst": str(d)}, needs_confirm=True,
                          confirm_message=f"Переместить файл?\n{s}\n→ {d}")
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
    wl = get_effective_whitelist(app_cfg)
    if not isinstance(paths, list) or not paths:
        return ToolResult(False, "Не переданы пути для удаления.")
    protected_roots = app_cfg.get("whitelist_roots") or []
    checked = []
    for p in paths:
        try:
            target = check_path(str(p), wl)
        except PathDeniedError as exc:
            return ToolResult(False, str(exc))
        if _is_whitelist_root(target, protected_roots):
            return ToolResult(False, f"Нельзя удалить разрешённую корневую папку целиком: {target}")
        if not target.exists():
            return ToolResult(False, f"Путь не найден: {target}")
        checked.append(target)
    confirm_msg = "Будут перемещены в Корзину:\n" + "\n".join(str(p) for p in checked)
    # Реальное удаление происходит только после подтверждения пользователем (в agent.py)
    return ToolResult(True, {"paths": [str(p) for p in checked]},
                      needs_confirm=True, confirm_message=confirm_msg)


MAX_WRITE_CHARS = 1_000_000
_BAD_NAME_CHARS = set('<>:"|?*') | {chr(c) for c in range(32)}


def _check_new_path(path: str, cfg_ref: dict | None) -> Path:
    """Путь для создания: внутри разрешённых папок, имя без запрещённых символов, ещё не существует."""
    target = check_path(path, get_effective_whitelist(cfg_ref))
    # Модели вставляют пробелы по краям имени (" заметки.txt"), а Windows ещё и
    # молча отбрасывает точки/пробелы в конце — нормализуем имя заранее.
    clean_name = target.name.strip().rstrip(" .")
    if clean_name and clean_name != target.name:
        target = check_path(str(target.with_name(clean_name)), get_effective_whitelist(cfg_ref))
    if any(ch in _BAD_NAME_CHARS for ch in target.name) or target.name.strip(" .") == "":
        raise PathDeniedError(f"Недопустимое имя: {target.name!r}")
    if target.exists():
        raise PathDeniedError(f"Уже существует, не перезаписываю: {target}")
    # Родитель должен быть в белом списке (создавать можно и вложенные папки).
    check_path(str(target.parent), get_effective_whitelist(cfg_ref))
    return target


@register("create_folder", needs_confirm=True)
def create_folder(path: str, cfg_ref: dict | None = None) -> ToolResult:
    """Создаёт новую папку (включая промежуточные) по полному пути внутри выбранной папки. Существующие не трогает."""
    app_cfg = cfg_ref or {}
    if not app_cfg.get("tools_modify_enabled", False):
        return ToolResult(False, "Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.")
    try:
        target = _check_new_path(path, app_cfg)
        return ToolResult(True, {"path": str(target)}, needs_confirm=True,
                          confirm_message=f"Создать папку?\n{target}")
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        return ToolResult(False, str(exc))


MAX_BATCH_FOLDERS = 200


@register("create_folders", needs_confirm=True)
def create_folders(paths: list, cfg_ref: dict | None = None) -> ToolResult:
    """Создаёт сразу несколько новых папок (список полных путей внутри выбранной папки) с одним подтверждением. Используй, когда нужно создать больше одной папки."""
    app_cfg = cfg_ref or {}
    if not app_cfg.get("tools_modify_enabled", False):
        return ToolResult(False, "Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.")
    if not isinstance(paths, list) or not paths:
        return ToolResult(False, "Передайте непустой список путей.")
    if len(paths) > MAX_BATCH_FOLDERS:
        return ToolResult(False, f"Слишком много папок за раз (больше {MAX_BATCH_FOLDERS}).")
    targets: list[Path] = []
    seen: set[str] = set()
    try:
        for raw in paths:
            target = _check_new_path(str(raw), app_cfg)
            key = str(target).casefold()
            if key not in seen:
                seen.add(key)
                targets.append(target)
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    names = "\n".join(str(t) for t in targets[:30])
    more = f"\n… и ещё {len(targets) - 30}" if len(targets) > 30 else ""
    return ToolResult(True, {"paths": [str(t) for t in targets]}, needs_confirm=True,
                      confirm_message=f"Создать папки ({len(targets)})?\n{names}{more}")


@register("write_text_file", needs_confirm=True)
def write_text_file(path: str, content: str, cfg_ref: dict | None = None) -> ToolResult:
    """Создаёт НОВЫЙ текстовый файл (txt, md, csv, py и т.п.) с указанным содержимым по полному пути внутри выбранной папки. Существующий файл не перезаписывает."""
    app_cfg = cfg_ref or {}
    if not app_cfg.get("tools_modify_enabled", False):
        return ToolResult(False, "Изменение файлов выключено. Включите «Разрешить инструменты изменения файлов» в настройках.")
    if not isinstance(content, str):
        return ToolResult(False, "content должен быть строкой")
    if len(content) > MAX_WRITE_CHARS:
        return ToolResult(False, f"Слишком большой текст (больше {MAX_WRITE_CHARS} символов).")
    try:
        target = _check_new_path(path, app_cfg)
        preview = content if len(content) <= 400 else content[:400] + "…"
        return ToolResult(True, {"path": str(target), "content": content}, needs_confirm=True,
                          confirm_message=f"Создать файл?\n{target}\n\nСодержимое ({len(content)} симв.):\n{preview}")
    except PathDeniedError as exc:
        return ToolResult(False, str(exc))
    except Exception as exc:
        return ToolResult(False, str(exc))


@register("open_path", needs_confirm=True)
def open_path(path: str, cfg_ref: dict | None = None) -> ToolResult:
    """Открывает файл или папку в стандартном приложении Windows."""
    wl = get_effective_whitelist(cfg_ref)
    try:
        p = check_path(path, wl)
        if not p.exists():
            return ToolResult(False, f"Путь не найден: {p}")
        target_kind = "папку" if p.is_dir() else "файл"
        return ToolResult(
            True,
            {"path": str(p)},
            needs_confirm=True,
            confirm_message=f"Открыть {target_kind} в Windows?\n{p}",
        )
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
    from typing import get_type_hints
    sig = inspect.signature(fn)
    try:
        type_hints = get_type_hints(fn)
    except Exception:
        type_hints = {}
    validated = {}
    for param_name, param in sig.parameters.items():
        if param_name == "cfg_ref":
            continue
        if param_name in arguments:
            value = arguments[param_name]
            annotation = type_hints.get(param_name, param.annotation)
            expected_type = annotation if annotation in (str, int, float, bool, list, dict) else type(param.default) if param.default is not inspect.Parameter.empty and param.default is not None else None
            try:
                if expected_type is int and isinstance(value, str):
                    value = int(value)
                elif expected_type is float and isinstance(value, str):
                    value = float(value)
                elif expected_type is bool and isinstance(value, str):
                    lowered = value.strip().lower()
                    if lowered not in {"true", "false", "1", "0", "yes", "no"}:
                        raise ValueError("ожидалось логическое значение")
                    value = lowered in {"true", "1", "yes"}
                elif expected_type in (list, dict) and isinstance(value, str):
                    value = json.loads(value)
                if expected_type and not isinstance(value, expected_type):
                    raise ValueError(f"ожидался тип {expected_type.__name__}")
                validated[param_name] = value
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                return {"ok": False, "data": f"Некорректный аргумент {param_name!r}: {exc}"}
        elif param.default == inspect.Parameter.empty:
            return {"ok": False, "data": f"Отсутствует обязательный аргумент: {param_name!r}"}

    try:
        result: ToolResult = fn(**validated, cfg_ref=app_cfg)
    except Exception as exc:
        logger.error("Ошибка инструмента %s: %s", name, exc)
        return {"ok": False, "data": str(exc)}

    # Обрабатываем подтверждение
    if result.needs_confirm:
        if not confirm_callback:
            return {
                "ok": False,
                "data": "Действие требует подтверждения пользователя, но обработчик подтверждения не предоставлен.",
                "needs_confirm": True,
                "confirm_message": result.confirm_message,
            }
        if not confirm_callback(result.confirm_message):
            return {"ok": False, "data": "Действие отменено пользователем."}

        # Любые изменения и запуски выполняются только после подтверждения.
        wl = get_effective_whitelist(app_cfg)
        if name == "open_path":
            try:
                target_path = check_path(result.data["path"], wl)
                if not target_path.exists():
                    return {"ok": False, "data": f"Путь не найден: {target_path}"}
                try:
                    os.startfile(str(target_path))
                except Exception:
                    subprocess.Popen(["explorer", str(target_path)], shell=False)
                return {"ok": True, "data": f"Открыто: {target_path}"}
            except Exception as exc:
                return {"ok": False, "data": f"Ошибка открытия: {exc}"}
        if name == "delete_to_recycle_bin":
            try:
                # Повторная проверка: между подтверждением и удалением путь мог
                # смениться (например, на ссылку за пределы белого списка).
                protected_roots = app_cfg.get("whitelist_roots") or []
                targets = []
                for p in result.data["paths"]:
                    target = check_path(p, wl)
                    if _is_whitelist_root(target, protected_roots):
                        raise PathDeniedError(f"Нельзя удалить разрешённую корневую папку: {target}")
                    targets.append(target)
                for target in targets:
                    send2trash.send2trash(str(target))
                return {"ok": True, "data": f"Удалено в Корзину: {[str(t) for t in targets]}"}
            except Exception as exc:
                return {"ok": False, "data": f"Ошибка удаления: {exc}"}
        if name == "move_file":
            try:
                import shutil
                src = check_path(result.data["src"], wl)
                dst = check_path(result.data["dst"], wl)
                if not src.exists() or dst.exists():
                    return {"ok": False, "data": "Источник изменился или целевой путь уже занят; файл не перемещён."}
                shutil.move(str(src), str(dst))
                return {"ok": True, "data": f"Перемещено: {src} → {dst}"}
            except Exception as exc:
                return {"ok": False, "data": f"Ошибка перемещения: {exc}"}
        if name == "sort_files_by_type":
            import shutil
            moved: list[tuple[Path, Path]] = []
            created_dirs: set[Path] = set()
            created_summary: Path | None = None
            root = check_path(result.data["root"], wl)
            try:
                for action in result.data["actions"]:
                    src = check_path(action["src"], wl)
                    dst = check_path(action["dst"], wl)
                    if src.parent != root or not src.is_file() or dst.parent.parent != root:
                        raise ValueError("Состав папки изменился после подтверждения; сортировка остановлена.")
                    if result.data.get("per_file") and dst.parent.exists():
                        raise ValueError(f"Папка назначения уже появилась: {dst.parent}")
                    if dst.exists():
                        dst = _available_destination(dst.parent, dst.name, set())
                    if not dst.parent.exists():
                        dst.parent.mkdir()
                        created_dirs.add(dst.parent)
                    shutil.move(str(src), str(dst))
                    moved.append((src, dst))
                summary_path = result.data.get("summary_path")
                if summary_path:
                    report = check_path(summary_path, wl)
                    if report.parent != root or report.exists():
                        raise ValueError("Путь для сводки изменился или уже занят.")
                    with report.open("x", encoding="utf-8", newline="\n") as report_file:
                        created_summary = report
                        report_file.write(result.data.get("summary_content", ""))
                message = f"Разложено файлов: {len(moved)}."
                if result.data.get("per_file"):
                    message += " Для каждого файла создана отдельная папка."
                else:
                    message += " Файлы разложены по папкам категорий."
                if created_summary:
                    message += f" Создана сводка «{created_summary.name}» (имена, типы и размеры файлов)."
                return {"ok": True, "data": f"{message} Папка: {root}."}
            except Exception as exc:
                rollback_errors = []
                if created_summary:
                    try:
                        created_summary.unlink(missing_ok=True)
                    except Exception as rollback_exc:
                        rollback_errors.append(str(rollback_exc))
                for src, dst in reversed(moved):
                    try:
                        if dst.exists() and not src.exists():
                            shutil.move(str(dst), str(src))
                    except Exception as rollback_exc:
                        rollback_errors.append(str(rollback_exc))
                for folder in sorted(created_dirs, key=lambda item: len(item.parts), reverse=True):
                    try:
                        folder.rmdir()
                    except OSError:
                        pass
                suffix = f" Откат выполнен с ошибками: {'; '.join(rollback_errors)}" if rollback_errors else " Изменения отменены."
                return {"ok": False, "data": f"Сортировка прервана: {exc}.{suffix}"}
        if name == "create_folders":
            created: list[Path] = []
            try:
                for raw in result.data["paths"]:
                    target = _check_new_path(raw, app_cfg)
                    target.mkdir(parents=True)
                    created.append(target)
                return {"ok": True, "data": f"Создано папок: {len(created)}."}
            except Exception as exc:
                return {"ok": False, "data": f"Создано папок: {len(created)}; дальше ошибка: {exc}"}
        if name in ("create_folder", "write_text_file"):
            try:
                # Повторная проверка после подтверждения: путь мог появиться за это время.
                target = _check_new_path(result.data["path"], app_cfg)
                if name == "create_folder":
                    target.mkdir(parents=True)
                    return {"ok": True, "data": f"Папка создана: {target}"}
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("x", encoding="utf-8", newline="") as f:
                    f.write(result.data["content"])
                return {"ok": True, "data": f"Файл создан: {target}"}
            except Exception as exc:
                return {"ok": False, "data": f"Не удалось создать: {exc}"}
        if name == "install_extension_from_library":
            try:
                import extension_library
                installed = extension_library.install_asset(
                    result.data["asset_id"], app_cfg, result.data.get("sha256")
                )
                if installed["kind"] == "skill":
                    return {"ok": True, "data": f"Скил «{installed['name']}» добавлен. Он будет доступен модели в следующих запросах."}
                return {"ok": True, "data": f"MCP «{installed['name']}» подключён; инструментов доступно: {installed['tools']}."}
            except Exception as exc:
                logger.exception("Не удалось установить расширение из библиотеки")
                return {"ok": False, "data": str(exc)}

    return result.to_dict()
