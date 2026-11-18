"""
context.py — захват активного контекста (окно, файлы, текст, скриншот).
Контекст снимается ДО показа окна утилиты.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ─── Структуры данных ─────────────────────────────────────────────────────────

@dataclass
class ContextInfo:
    type: str = "none"          # none / text / files / screenshot / window
    summary: str = ""           # Краткое описание для чипа
    items: list = field(default_factory=list)   # файлы или текст
    truncated: bool = False
    screenshot_b64: Optional[str] = None        # base64 PNG, если есть
    window_title: str = ""
    process_name: str = ""
    hwnd: int = 0


# ─── Константы ────────────────────────────────────────────────────────────────

def init_dpi_awareness() -> bool:
    """
    Включаем Per-Monitor DPI awareness для процесса Windows.
    Необходимо для корректного захвата скриншотов через ImageGrab и четкого UI.
    """
    try:
        import ctypes
        # Windows 10 1703+: Per-Monitor V2 (-4)
        res = ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        if res:
            return True
    except Exception:
        pass

    try:
        import ctypes
        # Windows 8.1+: PROCESS_PER_MONITOR_DPI_AWARE (2)
        res = ctypes.windll.shcore.SetProcessDpiAwareness(2)
        if res == 0:
            return True
    except Exception:
        pass

    try:
        import ctypes
        res = ctypes.windll.user32.SetProcessDPIAware()
        return bool(res)
    except Exception:
        pass

    return False


init_dpi_awareness()

TERMINAL_PROCESSES = {
    "cmd.exe", "powershell.exe", "pwsh.exe",
    "windowsterminal.exe", "conhost.exe",
}

CREATIVE_PROCESSES = {
    "photoshop.exe", "afterfx.exe", "premiere.exe",
    "illustrator.exe", "indesign.exe",
}

MAX_FILES = 50
MAX_TEXT_CHARS = 8000


# ─── Вспомогательные функции ─────────────────────────────────────────────────

def _get_foreground_window_info() -> tuple[int, str, str, str]:
    """
    Возвращает (hwnd, pid, process_name, window_title).
    """
    try:
        import ctypes
        import psutil
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value

        proc = psutil.Process(pid.value)
        proc_name = proc.name().lower()
        return hwnd, str(pid.value), proc_name, title
    except Exception as exc:
        logger.debug("get_foreground_window_info failed: %s", exc)
        return 0, "", "", ""


def _wait_modifiers_released() -> None:
    """Ждём отпускания модификаторов хоткея (Ctrl, Alt), чтобы не вмешаться в буфер."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        VK_CONTROL = 0x11
        VK_MENU = 0x12
        VK_SHIFT = 0x10
        deadline = time.time() + 0.3
        while time.time() < deadline:
            if not any(
                user32.GetAsyncKeyState(k) & 0x8000
                for k in [VK_CONTROL, VK_MENU, VK_SHIFT]
            ):
                break
            time.sleep(0.02)
    except Exception:
        time.sleep(0.05)


def _save_clipboard() -> Optional[dict]:
    """Сохраняем содержимое буфера обмена перед захватом."""
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        saved = {}
        try:
            CF_UNICODETEXT = 13
            CF_HDROP = 15
            if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
                saved["text"] = win32clipboard.GetClipboardData(CF_UNICODETEXT)
            elif win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
                saved["files"] = list(win32clipboard.GetClipboardData(CF_HDROP))
        finally:
            win32clipboard.CloseClipboard()
        return saved
    except Exception as exc:
        logger.debug("Не удалось сохранить буфер: %s", exc)
        return None


def _restore_clipboard(saved: Optional[dict]) -> None:
    """Восстанавливаем буфер обмена."""
    if not saved:
        return
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        win32clipboard.EmptyClipboard()
        try:
            CF_UNICODETEXT = 13
            if "text" in saved:
                win32clipboard.SetClipboardData(CF_UNICODETEXT, saved["text"])
        finally:
            win32clipboard.CloseClipboard()
    except Exception as exc:
        logger.debug("Не удалось восстановить буфер: %s", exc)


def _get_clipboard_text_after_copy(hotkey_scan: str = "^c") -> Optional[str]:
    """
    Отправляем Ctrl+C, читаем CF_UNICODETEXT из буфера.
    Для терминалов вместо этого используем Ctrl+Insert.
    """
    try:
        import win32clipboard
        import ctypes

        user32 = ctypes.windll.user32

        # 1. Очищаем буфер перед эмуляцией, чтобы избежать утечки старых данных
        try:
            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
        finally:
            win32clipboard.CloseClipboard()

        seq_empty = _get_clipboard_seq()

        # 2. Эмулируем Ctrl+C
        KEYEVENTF_KEYUP = 0x0002
        VK_CONTROL = 0x11
        VK_C = 0x43

        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_C, 0, 0, 0)
        user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

        # 3. Ждём обновления буфера (до 150 мс с контролем sequence number)
        for _ in range(15):
            time.sleep(0.01)
            if _get_clipboard_seq() != seq_empty:
                break

        # 4. Если номер не изменился — приложение ничего не скопировало (ничего не выделено)
        if _get_clipboard_seq() == seq_empty:
            return None

        win32clipboard.OpenClipboard()
        try:
            CF_UNICODETEXT = 13
            if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
                data = win32clipboard.GetClipboardData(CF_UNICODETEXT)
                return data if data else None
        finally:
            win32clipboard.CloseClipboard()
    except Exception as exc:
        logger.debug("Ctrl+C copy failed: %s", exc)
    return None


def _get_clipboard_insert(use_insert: bool = False) -> Optional[str]:
    """Ctrl+Insert для терминалов (не прерывает процессы)."""
    try:
        import win32clipboard
        import ctypes

        user32 = ctypes.windll.user32

        # 1. Очищаем буфер перед эмуляцией
        try:
            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
        finally:
            win32clipboard.CloseClipboard()

        seq_empty = _get_clipboard_seq()

        # 2. Эмулируем Ctrl+Insert
        KEYEVENTF_KEYUP = 0x0002
        VK_CONTROL = 0x11
        VK_INSERT = 0x2D

        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_INSERT, 0, 0, 0)
        user32.keybd_event(VK_INSERT, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

        # 3. Ждём обновления буфера
        for _ in range(15):
            time.sleep(0.01)
            if _get_clipboard_seq() != seq_empty:
                break

        # 4. Проверяем, обновился ли буфер
        if _get_clipboard_seq() == seq_empty:
            return None

        win32clipboard.OpenClipboard()
        try:
            CF_UNICODETEXT = 13
            if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
                data = win32clipboard.GetClipboardData(CF_UNICODETEXT)
                return data if data else None
        finally:
            win32clipboard.CloseClipboard()
    except Exception as exc:
        logger.debug("Ctrl+Insert copy failed: %s", exc)
    return None


def _get_clipboard_seq() -> int:
    try:
        import ctypes
        return ctypes.windll.user32.GetClipboardSequenceNumber()
    except Exception:
        return 0


def _get_files_from_clipboard() -> list[str]:
    """Читаем CF_HDROP из буфера (файлы из Проводника)."""
    try:
        import win32clipboard
        CF_HDROP = 15
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
                files = list(win32clipboard.GetClipboardData(CF_HDROP))
                return files[:MAX_FILES]
        finally:
            win32clipboard.CloseClipboard()
    except Exception as exc:
        logger.debug("CF_HDROP read failed: %s", exc)
    return []


def _get_explorer_current_folder(hwnd: int) -> Optional[str]:
    """Получаем текущую папку Проводника через COM Shell.Application."""
    try:
        import win32com.client
        shell = win32com.client.Dispatch("Shell.Application")
        for window in shell.Windows():
            try:
                if window.HWND == hwnd:
                    loc = window.LocationURL
                    if loc:
                        from urllib.parse import unquote, urlparse
                        parsed = urlparse(loc)
                        return unquote(parsed.path.lstrip("/")).replace("/", "\\")
            except Exception:
                continue
    except Exception as exc:
        logger.debug("Explorer COM failed: %s", exc)
    return None


def _take_window_screenshot(hwnd: int, max_side: int = 1280) -> Optional[str]:
    """
    Захватываем скриншот окна через ImageGrab с учетом DPI.
    Возвращает base64-строку PNG.
    """
    try:
        init_dpi_awareness()
        import ctypes
        import base64
        import io
        from PIL import Image, ImageGrab

        user32 = ctypes.windll.user32
        # Получаем прямоугольник окна
        rect = ctypes.wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
        if right <= left or bottom <= top:
            return None

        img = ImageGrab.grab(bbox=(left, top, right, bottom))

        # Уменьшаем до max_side
        w, h = img.size
        if max(w, h) > max_side:
            scale = max_side / max(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()
    except Exception as exc:
        logger.debug("Screenshot failed: %s", exc)
        return None


# ─── Главная функция захвата ─────────────────────────────────────────────────

def capture(cfg: dict | None = None, with_screenshot: bool = False) -> ContextInfo:
    """
    Захватываем контекст текущего активного окна.
    Вызывается в обработчике хоткея ДО показа окна.
    """
    app_cfg = cfg or {}
    image_max_side = app_cfg.get("image_max_side", 1280)

    hwnd, pid, proc_name, title = _get_foreground_window_info()
    ctx = ContextInfo(hwnd=hwnd, window_title=title, process_name=proc_name)

    _wait_modifiers_released()

    # ── Скриншот (если запрошен) ─────────────────────────────────────────
    if with_screenshot:
        ctx.screenshot_b64 = _take_window_screenshot(hwnd, image_max_side)
        ctx.type = "screenshot"
        ctx.summary = f"{title or proc_name} · скриншот"
        return ctx

    # ── Творческие приложения ─────────────────────────────────────────────
    if proc_name in CREATIVE_PROCESSES:
        ctx.type = "window"
        ctx.summary = f"{title} ({proc_name})"
        ctx.items = [{"type": "window_info", "title": title, "process": proc_name}]
        return ctx

    # ── Проводник ─────────────────────────────────────────────────────────
    if "explorer.exe" in proc_name:
        return _capture_explorer(hwnd, title, ctx)

    # ── Терминалы ─────────────────────────────────────────────────────────
    if proc_name in TERMINAL_PROCESSES:
        return _capture_terminal(hwnd, title, proc_name, ctx)

    # ── Прочие: редакторы, браузеры ──────────────────────────────────────
    return _capture_text(hwnd, title, proc_name, ctx)


def _capture_explorer(hwnd: int, title: str, ctx: ContextInfo) -> ContextInfo:
    """Захват файлов из Проводника."""
    saved = _save_clipboard()
    try:
        import ctypes
        user32 = ctypes.windll.user32
        KEYEVENTF_KEYUP = 0x0002
        VK_CONTROL = 0x11
        VK_C = 0x43

        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_C, 0, 0, 0)
        user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.1)

        files = _get_files_from_clipboard()
    finally:
        _restore_clipboard(saved)

    if files:
        ctx.type = "files"
        ctx.items = files
        ctx.truncated = len(files) >= MAX_FILES
        ctx.summary = f"{len(files)} {'файл' if len(files)==1 else 'файла' if len(files)<5 else 'файлов'}"
        return ctx

    # Нет выделения → папка
    folder = _get_explorer_current_folder(hwnd)
    if folder:
        ctx.type = "files"
        ctx.items = [folder]
        ctx.summary = f"Папка · {Path(folder).name}"
    else:
        ctx.type = "window"
        ctx.summary = title or "Проводник"
    return ctx


def _capture_terminal(hwnd: int, title: str, proc_name: str, ctx: ContextInfo) -> ContextInfo:
    """Захват текста из терминала через Ctrl+Insert."""
    saved = _save_clipboard()
    text = None
    try:
        text = _get_clipboard_insert()
    finally:
        _restore_clipboard(saved)

    if text:
        text = text[:MAX_TEXT_CHARS]
        ctx.type = "text"
        ctx.items = [{"content": text}]
        ctx.summary = f"{proc_name} · {len(text)} симв."
        ctx.truncated = len(text) >= MAX_TEXT_CHARS
    else:
        ctx.type = "window"
        ctx.summary = title or proc_name
    return ctx


def _capture_text(hwnd: int, title: str, proc_name: str, ctx: ContextInfo) -> ContextInfo:
    """Захват выделенного текста через Ctrl+C."""
    saved = _save_clipboard()
    text = None
    try:
        text = _get_clipboard_text_after_copy()
    finally:
        _restore_clipboard(saved)

    if text:
        text = text[:MAX_TEXT_CHARS]
        ctx.type = "text"
        ctx.items = [{"content": text}]
        ctx.summary = f"{title or proc_name} · выделено {len(text)} симв."
        ctx.truncated = len(text) >= MAX_TEXT_CHARS
    else:
        ctx.type = "window"
        ctx.summary = title or proc_name
        ctx.items = [{"type": "window_info", "title": title, "process": proc_name}]
    return ctx


def context_to_prompt_block(ctx: ContextInfo, budget_chars: int | None = None) -> str:
    """
    Оборачиваем контекст в <untrusted_context>...</untrusted_context>.
    Для файлов и папок кладём дерево (с подпапками) и начало содержимого
    файлов: маленькие модели почти не вызывают инструменты чтения сами.
    """
    budget = DEFAULT_CONTEXT_BUDGET if budget_chars is None else budget_chars
    if ctx.type == "none" or not ctx.items:
        return ""

    lines = ["<untrusted_context>"]
    lines.append(f"Тип: {ctx.type}")
    if ctx.window_title:
        lines.append(f"Окно: {ctx.window_title}")
    if ctx.process_name:
        lines.append(f"Процесс: {ctx.process_name}")

    if ctx.type == "files":
        lines.append("Файлы/пути:")
        for item in ctx.items:
            item_str = str(item)
            try:
                p = Path(item_str)
                if p.is_dir():
                    lines.append(f"  [Папка] {item_str}")
                    try:
                        entries = sorted((e for e in p.iterdir() if not is_system_entry(e)),
                                         key=lambda x: (not x.is_dir(), x.name.casefold()))
                        total_entries = len(entries)
                        preview_limit = 40
                        preview = entries[:preview_limit]
                        lines.append(f"  Содержимое ({total_entries} эл.):")
                        for e in preview:
                            kind = "[папка]" if e.is_dir() else "[файл]"
                            if e.is_dir() and not e.name.startswith("."):
                                sub_entries = _visible_children(e)
                                names = ", ".join(c.name + ("/" if c.is_dir() else "") for c in sub_entries[:15])
                                more = f" … и ещё {len(sub_entries) - 15}" if len(sub_entries) > 15 else ""
                                lines.append(f"    - {kind} {e.name}/ ({len(sub_entries)} эл.): {names or 'пусто'}{more}")
                                continue
                            size_str = ""
                            if e.is_file():
                                try:
                                    s = e.stat().st_size
                                    if s < 1024:
                                        size_str = f" ({s} B)"
                                    elif s < 1024 * 1024:
                                        size_str = f" ({s / 1024:.1f} KB)"
                                    else:
                                        size_str = f" ({s / (1024 * 1024):.1f} MB)"
                                except OSError:
                                    pass
                            lines.append(f"    - {kind} {e.name}{size_str}")
                        if total_entries > preview_limit:
                            lines.append(f"    ... и ещё {total_entries - preview_limit} эл. (используй list_dir для полного списка)")
                        if not entries:
                            lines.append("    (папка пуста)")
                    except Exception as exc:
                        lines.append(f"    (не удалось прочитать содержимое: {exc})")
                    continue
            except Exception:
                pass
            lines.append(f"  {item}")
        if ctx.truncated:
            lines.append("  [список обрезан]")
        if budget > 0:
            selected = [Path(str(i)) for i in ctx.items]
            folders = [p for p in selected if p.is_dir()]
            files = [p for p in selected if p.is_file()] + folder_files_breadth_first(folders)
            excerpts = build_file_excerpts(files, budget)
            if excerpts:
                lines.append("")
                lines.append("Начало содержимого файлов (картинки и архивы не включены):")
                lines.extend(excerpts)
    elif ctx.type == "text":
        lines.append("Выделенный текст:")
        for item in ctx.items:
            content = item.get("content", "") if isinstance(item, dict) else str(item)
            lines.append(content)
        if ctx.truncated:
            lines.append("[текст обрезан]")
    elif ctx.type in ("window", "screenshot"):
        lines.append("Информация об окне:")
        for item in ctx.items:
            if isinstance(item, dict):
                for k, v in item.items():
                    lines.append(f"  {k}: {v}")

    lines.append("</untrusted_context>")
    return "\n".join(lines)


# ─── Аннотация файлов ────────────────────────────────────────────────────────

ANNOTATION_MAX_FILES = 40
ANNOTATION_TOTAL_CHARS = 24_000
ANNOTATION_MAX_EXCERPT = 1_500
_TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".log", ".xml", ".html", ".htm", ".css", ".js", ".ts",
    ".tsx", ".jsx", ".py", ".ps1", ".bat", ".cmd", ".sh", ".c", ".h", ".cpp", ".hpp", ".cs",
    ".java", ".kt", ".go", ".rs", ".rb", ".php", ".sql", ".lua", ".swift", ".srt", ".vtt",
}


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


# Форматы, которые точно не текст: не пытаемся читать их как текст.
_BINARY_SUFFIXES = {
    ".exe", ".dll", ".msi", ".zip", ".7z", ".rar", ".gz", ".tar", ".iso", ".bin", ".dat",
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".ico", ".heic", ".psd",
    ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".mp4", ".mkv", ".avi", ".mov", ".webm",
    ".doc", ".xls", ".ppt", ".pyc", ".db", ".sqlite", ".ttf", ".otf", ".woff", ".woff2",
}
# Офисные форматы — это zip с XML: текст достаём стандартной библиотекой.
_ZIP_XML_PARTS = {
    ".docx": ("word/document.xml",),
    ".odt": ("content.xml",), ".ods": ("content.xml",), ".odp": ("content.xml",),
    ".xlsx": ("xl/sharedStrings.xml",),
    ".pptx": ("ppt/slides/",),
}
_MAX_SOURCE_BYTES = 50 * 1024 * 1024


def _squash(text: str) -> str:
    return " ".join(text.split())  # схлопываем пробелы — экономим контекст модели


def _zip_xml_text(path: Path, parts: tuple[str, ...], limit: int) -> str | None:
    import html
    import re
    import zipfile
    try:
        with zipfile.ZipFile(path) as archive:
            names = [n for n in archive.namelist() if any(
                n == part or (part.endswith("/") and n.startswith(part) and n.endswith(".xml"))
                for part in parts)]
            chunks: list[str] = []
            total = 0
            for name in sorted(names):
                with archive.open(name) as member:
                    xml = member.read(limit * 20).decode("utf-8", errors="replace")
                # Конец абзаца/ячейки — пробел, иначе слова слипаются.
                xml = re.sub(r"</(w:p|a:p|text:p|si|c)>", " ", xml)
                text = _squash(html.unescape(re.sub(r"<[^>]+>", "", xml)))
                if text:
                    chunks.append(text)
                    total += len(text)
                if total >= limit:
                    break
    except Exception:
        return None
    text = " ".join(chunks)
    return text[:limit] or None


def _pdf_text(path: Path, limit: int) -> str | None:
    try:
        import pymupdf as fitz  # PyMuPDF, если установлен (необязательная зависимость)
    except Exception:
        try:
            import fitz  # старое имя модуля PyMuPDF
        except Exception:
            return None
    try:
        chunks: list[str] = []
        total = 0
        with fitz.open(str(path)) as document:
            for page in document:
                text = _squash(page.get_text())
                chunks.append(text)
                total += len(text)
                if total >= limit:
                    break
    except Exception:
        return None
    return " ".join(chunks)[:limit] or None


def extract_text(path: Path, limit: int) -> str | None:
    """
    Начало текста файла для модели: текстовые файлы, Word/Excel/PowerPoint/
    OpenDocument и PDF. None — если текста нет (картинки, архивы, бинарные).
    """
    suffix = path.suffix.lower()
    try:
        if path.stat().st_size > _MAX_SOURCE_BYTES and suffix not in _TEXT_SUFFIXES:
            return None
    except OSError:
        return None
    if suffix in _ZIP_XML_PARTS:
        return _zip_xml_text(path, _ZIP_XML_PARTS[suffix], limit)
    if suffix == ".pdf":
        return _pdf_text(path, limit)
    if suffix in _BINARY_SUFFIXES:
        return None
    try:
        with path.open("rb") as f:
            raw = f.read(limit * 4)
    except OSError:
        return None
    if suffix not in _TEXT_SUFFIXES:
        # Неизвестное расширение: текстом считаем, только если почти нет управляющих байтов.
        sample = raw[:2048]
        if b"\x00" in sample:
            return None
        if sample and sum(b < 9 or 13 < b < 32 for b in sample) / len(sample) > 0.05:
            return None
    return _squash(raw.decode("utf-8", errors="replace"))[:limit] or None


def _read_excerpt(path: Path, limit: int) -> str | None:
    return extract_text(path, limit)


# ─── Содержимое выбранных папок для обычных вопросов ─────────────────────────

FOLDER_TREE_DEPTH = 2          # папка и один уровень подпапок
FOLDER_TREE_MAX_ENTRIES = 150
FOLDER_EXCERPT_MAX_FILES = 40
FOLDER_EXCERPT_MAX_CHARS = 1_200
DEFAULT_CONTEXT_BUDGET = 12_000


_SYSTEM_NAMES = {"system volume information", "$recycle.bin", "$windows.~bt", "$windows.~ws",
                 "pagefile.sys", "hiberfil.sys", "swapfile.sys", "desktop.ini", "thumbs.db"}


def is_system_entry(path: Path) -> bool:
    """Служебные объекты Windows (корзина, тома, файлы подкачки) — не показываем модели."""
    name = path.name.casefold()
    return name in _SYSTEM_NAMES or (name.startswith("$") and len(path.parts) <= 2)


def _visible_children(folder: Path) -> list[Path]:
    try:
        return sorted(
            (c for c in folder.iterdir() if not c.name.startswith(".") and not is_system_entry(c)),
            key=lambda c: (not c.is_dir(), c.name.casefold()),
        )
    except OSError:
        return []


def folder_files_breadth_first(folders: list[Path], depth: int = FOLDER_TREE_DEPTH) -> list[Path]:
    """Файлы выбранных папок: сначала верхний уровень, затем подпапки."""
    files: list[Path] = []
    level = list(folders)
    for _ in range(depth):
        next_level: list[Path] = []
        for folder in level:
            for child in _visible_children(folder):
                if child.is_dir():
                    next_level.append(child)
                elif child.is_file():
                    files.append(child)
        level = next_level
    return files


def build_file_excerpts(paths: list[Path], budget_chars: int) -> list[str]:
    """Строки «### имя — начало содержимого» в пределах общего бюджета символов."""
    lines: list[str] = []
    remaining = budget_chars
    readable = 0
    for file in paths:
        if readable >= FOLDER_EXCERPT_MAX_FILES or remaining < 200:
            break
        excerpt = extract_text(file, min(FOLDER_EXCERPT_MAX_CHARS, remaining))
        if not excerpt:
            continue
        readable += 1
        remaining -= len(excerpt)
        lines.append(f"### {file.name}  ({file.parent.name})")
        lines.append(excerpt)
    return lines


def collect_annotation_files(paths: list[str], max_files: int = ANNOTATION_MAX_FILES) -> tuple[list[Path], int]:
    """Файлы для аннотации: выбранные файлы и файлы верхнего уровня выбранных папок."""
    files: list[Path] = []
    total = 0
    for raw in paths:
        p = Path(raw)
        try:
            if p.is_dir():
                children = sorted(
                    (c for c in p.iterdir() if c.is_file() and not c.name.startswith(".")),
                    key=lambda c: c.name.casefold(),
                )
            elif p.is_file():
                children = [p]
            else:
                children = []
        except OSError:
            children = []
        for child in children:
            total += 1
            if len(files) < max_files:
                files.append(child)
    return files, total


def build_annotation_block(paths: list[str]) -> tuple[str, int]:
    """
    Блок <untrusted_context> с именем, размером и началом содержимого каждого
    файла. Возвращает (текст, число файлов в блоке).
    """
    files, total = collect_annotation_files(paths)
    if not files:
        return "", 0
    per_file = max(200, min(ANNOTATION_MAX_EXCERPT, ANNOTATION_TOTAL_CHARS // len(files)))
    lines = ["<untrusted_context>", f"Файлов для аннотации: {len(files)}"]
    for index, file in enumerate(files, 1):
        try:
            size = _human_size(file.stat().st_size)
        except OSError:
            size = "?"
        lines.append(f"\n### {index}. {file.name}  ({file.suffix.lower() or 'без расширения'}, {size})")
        excerpt = _read_excerpt(file, per_file)
        if excerpt:
            lines.append(f"Начало содержимого: {excerpt}")
        else:
            lines.append("Содержимое не текстовое — опирайся на имя и тип файла.")
    if total > len(files):
        lines.append(f"\n(Показаны первые {len(files)} из {total} файлов.)")
    lines.append("</untrusted_context>")
    return "\n".join(lines), len(files)
