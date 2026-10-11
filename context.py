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
        import win32con
        import ctypes

        user32 = ctypes.windll.user32
        # Ctrl+C
        KEYEVENTF_KEYUP = 0x0002
        VK_CONTROL = 0x11
        VK_C = 0x43

        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_C, 0, 0, 0)
        user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

        time.sleep(0.08)  # Ждём обновления буфера

        seq_before = _get_clipboard_seq()
        time.sleep(0.05)
        seq_after = _get_clipboard_seq()

        win32clipboard.OpenClipboard()
        try:
            CF_UNICODETEXT = 13
            if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return win32clipboard.GetClipboardData(CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
    except Exception as exc:
        logger.debug("Ctrl+C copy failed: %s", exc)
    return None


def _get_clipboard_insert(use_insert: bool = False) -> Optional[str]:
    """Ctrl+Insert для терминалов (не прерывает процессы)."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        KEYEVENTF_KEYUP = 0x0002
        VK_CONTROL = 0x11
        VK_INSERT = 0x2D

        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_INSERT, 0, 0, 0)
        user32.keybd_event(VK_INSERT, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

        time.sleep(0.08)

        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            CF_UNICODETEXT = 13
            if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return win32clipboard.GetClipboardData(CF_UNICODETEXT)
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
    Захватываем скриншот окна через PrintWindow.
    Возвращает base64-строку PNG.
    """
    try:
        import ctypes
        import base64
        import io
        from PIL import Image, ImageGrab

        user32 = ctypes.windll.user32
        # Получаем прямоугольник окна
        rect = ctypes.wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom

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


def context_to_prompt_block(ctx: ContextInfo) -> str:
    """
    Оборачиваем контекст в <untrusted_context>...</untrusted_context>.
    """
    if ctx.type == "none" or not ctx.items:
        return ""

    lines = [f"<untrusted_context>"]
    lines.append(f"Тип: {ctx.type}")
    if ctx.window_title:
        lines.append(f"Окно: {ctx.window_title}")
    if ctx.process_name:
        lines.append(f"Процесс: {ctx.process_name}")

    if ctx.type == "files":
        lines.append("Файлы/пути:")
        for item in ctx.items:
            lines.append(f"  {item}")
        if ctx.truncated:
            lines.append("  [список обрезан]")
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
