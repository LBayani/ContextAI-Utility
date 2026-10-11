"""
app.py — вход: single-instance, трей, хоткей, окно, JS-мост, CLI-флаги.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import sys
import threading
import time
import queue
from pathlib import Path
from typing import Any, Optional

import psutil
import webview  # pywebview

import config as cfg_module
import agent as agent_module
import context as context_module
import hardware as hw_module
import ollama_manager as om
import tools as tools_module
import extensions as ext_module

# ─── Настройка логов ─────────────────────────────────────────────────────────

def setup_logging(debug: bool = False) -> None:
    cfg_module._ensure_dirs()
    handlers: list[logging.Handler] = []

    # Файловый хендлер с ротацией
    try:
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(
            cfg_module.LOG_DIR / "app.log",
            maxBytes=1024 * 1024,  # 1 МБ
            backupCount=5,
            encoding="utf-8",
        )
        fh.setLevel(logging.DEBUG if debug else logging.INFO)
        handlers.append(fh)
    except Exception:
        pass

    if debug:
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(logging.DEBUG)
        handlers.append(ch)

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )

logger = logging.getLogger(__name__)

# ─── Single-Instance через именованный мьютекс ────────────────────────────────

MUTEX_NAME = "Global\\ContextAI_SingleInstance"
_mutex_handle = None


def ensure_single_instance(paths: list[str] | None = None) -> bool:
    """
    Создаём именованный мьютекс. Если уже существует — другой экземпляр запущен.
    Возвращает True если мы — первый экземпляр.
    """
    global _mutex_handle
    kernel32 = ctypes.windll.kernel32
    _mutex_handle = kernel32.CreateMutexW(None, True, MUTEX_NAME)
    err = kernel32.GetLastError()
    if err == 183:  # ERROR_ALREADY_EXISTS
        # Посылаем сигнал первому экземпляру показать окно (с путями, если переданы)
        _signal_existing_instance(paths)
        return False
    return True


def _signal_existing_instance(paths: list[str] | None = None) -> None:
    """Находим окно первого экземпляра и показываем его."""
    flag_file = cfg_module.DATA_DIR / "show_window.flag"
    try:
        flag_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {"paths": paths or []}
        flag_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        try:
            flag_file.touch()
        except Exception:
            pass


def _watch_show_flag(app: "ContextAIApp") -> None:
    """Фоновый поток: следим за флагом от второго экземпляра."""
    flag_file = cfg_module.DATA_DIR / "show_window.flag"
    while True:
        try:
            if flag_file.exists():
                paths = []
                try:
                    content = flag_file.read_text(encoding="utf-8").strip()
                    if content:
                        data = json.loads(content)
                        paths = data.get("paths", [])
                except Exception:
                    pass
                flag_file.unlink(missing_ok=True)
                if paths:
                    app.show_with_paths(paths)
                else:
                    app.show_window()
        except Exception:
            pass
        time.sleep(0.3)


# ─── Хоткей через RegisterHotKey ─────────────────────────────────────────────

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

VK_SPACE = 0x20
VK_MAP = {
    "space": 0x20, "a": 0x41, "b": 0x42, "c": 0x43,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
}

WM_HOTKEY = 0x0312


def _vk_code(key: str) -> int:
    k = key.lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        return ord(k.upper())
    return VK_SPACE


def _mods_flags(mods: list[str]) -> int:
    flags = MOD_NOREPEAT
    for m in mods:
        if m == "ctrl":
            flags |= MOD_CONTROL
        elif m == "alt":
            flags |= MOD_ALT
        elif m == "shift":
            flags |= MOD_SHIFT
    return flags


class HotkeyThread(threading.Thread):
    """Поток, регистрирующий хоткей и обрабатывающий WM_HOTKEY через цикл сообщений."""

    def __init__(self, app: "ContextAIApp"):
        super().__init__(daemon=True, name="hotkey-thread")
        self.app = app
        self._running = True

    def run(self) -> None:
        user32 = ctypes.windll.user32
        self._register_hotkeys(user32)
        msg = ctypes.wintypes.MSG()
        while self._running:
            ret = user32.GetMessageW(ctypes.byref(msg), None, WM_HOTKEY, WM_HOTKEY)
            if ret <= 0:
                break
            if msg.message == WM_HOTKEY:
                hid = msg.wParam
                if hid == 1:
                    self.app.on_hotkey()
                elif hid == 2:
                    self.app.on_hotkey_screenshot()

    def _register_hotkeys(self, user32) -> None:
        cfg = self.app.cfg
        hk = cfg.get("hotkey", {"modifiers": ["ctrl", "alt"], "key": "space"})
        mods = _mods_flags(hk.get("modifiers", ["ctrl", "alt"]))
        vk = _vk_code(hk.get("key", "space"))
        if not user32.RegisterHotKey(None, 1, mods, vk):
            logger.warning("Не удалось зарегистрировать основной хоткей")

        hk2 = cfg.get("hotkey_screenshot",
                       {"modifiers": ["ctrl", "alt", "shift"], "key": "space"})
        mods2 = _mods_flags(hk2.get("modifiers", ["ctrl", "alt", "shift"]))
        vk2 = _vk_code(hk2.get("key", "space"))
        if not user32.RegisterHotKey(None, 2, mods2, vk2):
            logger.warning("Не удалось зарегистрировать хоткей скриншота")

    def stop(self) -> None:
        self._running = False
        user32 = ctypes.windll.user32
        user32.UnregisterHotKey(None, 1)
        user32.UnregisterHotKey(None, 2)
        user32.PostQuitMessage(0)


# ─── Трей ─────────────────────────────────────────────────────────────────────

def _make_tray_icon() -> "PIL.Image.Image":
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Простая иконка: градиентный кружок
    draw.ellipse([4, 4, 60, 60], fill="#0071e3")
    draw.text((20, 18), "AI", fill="white")
    return img


def setup_tray(app: "ContextAIApp") -> None:
    import pystray
    from PIL import Image

    icon_img = _make_tray_icon()
    menu = pystray.Menu(
        pystray.MenuItem("ContextAI", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Показать", lambda: app.show_window()),
        pystray.MenuItem("Настройки", lambda: app.open_settings_from_tray()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", lambda: app.quit()),
    )
    app.tray = pystray.Icon("ContextAI", icon_img, "ContextAI", menu)
    threading.Thread(target=app.tray.run, daemon=True, name="tray").start()


# ─── JS API (мост Python ↔ JS) ───────────────────────────────────────────────

class JSBridge:
    """Методы этого класса доступны из JS через window.pywebview.api.*"""

    def __init__(self, app: "ContextAIApp"):
        self.app = app

    def get_initial_state(self) -> dict:
        app = self.app
        cfg = app.cfg
        caps = cfg.get("capabilities", {})
        wl = cfg.get("whitelist_roots") or cfg_module.get_whitelist_defaults()
        return {
            "model": cfg.get("model", "qwen3-vl:2b"),
            "animations": cfg.get("animations", True),
            "capabilities": caps,
            "quick_commands": cfg.get("quick_commands", []),
            "needs_setup": not cfg_module.CONFIG_FILE.exists() or app.needs_setup,
            "whitelist_roots": wl,
        }

    def send_message(self, text: str, context_chips: list) -> None:
        """Отправляем сообщение в агент."""
        self.app.send_message(text, context_chips)

    def stop_generation(self) -> None:
        if self.app.current_agent:
            self.app.current_agent.stop()

    def set_deep_thinking(self, enabled: bool) -> None:
        self.app.cfg["deep_thinking"] = enabled

    def set_see_window(self, enabled: bool) -> None:
        self.app.cfg["see_window_default"] = enabled

    def set_pinned(self, pinned: bool) -> None:
        self.app.pinned = pinned

    def hide_window(self) -> None:
        if not self.app.pinned:
            self.app.hide_window()

    def retry_setup(self) -> None:
        self.app.run_setup()

    def get_settings(self) -> dict:
        return dict(self.app.cfg)

    def set_setting(self, key: str, value: Any) -> None:
        self.app.cfg[key] = value
        cfg_module.save(self.app.cfg)

    def reset_system_prompt(self) -> str:
        default = cfg_module.DEFAULT_CONFIG["system_prompt"]
        self.app.cfg["system_prompt"] = default
        cfg_module.save(self.app.cfg)
        return default

    def set_model(self, model: str) -> None:
        self.app.cfg["model"] = model
        cfg_module.save(self.app.cfg)

    def list_models(self) -> list:
        port = self.app.cfg.get("ollama_port", 11434)
        return om.list_models(port)

    def pull_model(self, model: str) -> None:
        def run():
            port = self.app.cfg.get("ollama_port", 11434)

            def progress(status, frac):
                self.app._js(f"window.onSetupProgress && showToast({json.dumps(status)})")

            ok = om.pull_model(model, port, progress)
            msg = f"Модель {model} загружена" if ok else f"Ошибка загрузки {model}"
            self.app._js(f"showToast({json.dumps(msg)})")
        threading.Thread(target=run, daemon=True).start()

    def delete_model(self, model: str) -> None:
        port = self.app.cfg.get("ollama_port", 11434)
        om.delete_model(model, port)

    def import_gguf(self) -> None:
        # TODO: открыть диалог выбора файла через webview
        pass

    def get_hardware_info(self) -> dict:
        hw = hw_module.detect()
        return {
            "gpu": {
                "name": hw.gpu.name,
                "vram_total_mb": hw.gpu.vram_total_mb,
                "vram_free_mb": hw.gpu.vram_free_mb,
                "gpu_type": hw.gpu.gpu_type,
                "is_discrete": hw.gpu.is_discrete,
            },
            "ram_total_mb": hw.ram_total_mb,
            "ram_free_mb": hw.ram_free_mb,
            "physical_cores": hw.physical_cores,
            "logical_cores": hw.logical_cores,
            "on_battery": hw.on_battery,
        }

    def recalibrate(self) -> None:
        def run():
            hw = hw_module.detect()
            profile = hw_module.choose_profile(hw)
            url = f"http://127.0.0.1:{self.app.cfg.get('ollama_port', 11434)}"
            result = hw_module.calibrate(profile, url, self.app.cfg.get("model", "qwen3-vl:2b"))
            self.app.cfg["profile"] = result["profile"].to_dict()
            self.app.cfg["hw_speed"] = result["tokens_per_sec"]
            cfg_module.save(self.app.cfg)
            msg = f"Готово: {result['tokens_per_sec']} ток/с"
            self.app._js(f"showToast({json.dumps(msg)})")
        threading.Thread(target=run, daemon=True).start()

    def set_hotkey(self, mods: list, key: str) -> None:
        self.app.cfg["hotkey"] = {"modifiers": mods, "key": key}
        cfg_module.save(self.app.cfg)
        # Перезапускаем хоткей
        if self.app.hotkey_thread:
            self.app.hotkey_thread.stop()
        self.app.hotkey_thread = HotkeyThread(self.app)
        self.app.hotkey_thread.start()

    def remove_context(self, chip_id: str) -> None:
        self.app.context_chips.pop(chip_id, None)

    def quick_command(self, idx: int) -> None:
        cmds = self.app.cfg.get("quick_commands", [])
        if 0 <= idx < len(cmds):
            cmd = cmds[idx]
            prompt = cmd.get("prompt", "")
            # Подставляем плейсхолдеры
            ctx_text = ""
            for chip in self.app.context_chips.values():
                ctx_text += context_module.context_to_prompt_block(
                    context_module.ContextInfo(**chip) if isinstance(chip, dict) else chip
                )
            prompt = prompt.replace("{context}", ctx_text)
            self.app.send_message(prompt, list(self.app.context_chips.values()))

    def paste_to_source_window(self, text: str) -> None:
        self.app.paste_to_source_window(text)

    def replace_selection(self, text: str) -> None:
        self.app.replace_selection(text)

    def clear_history(self) -> None:
        try:
            cfg_module.HISTORY_DB.unlink(missing_ok=True)
        except Exception:
            pass

    def add_skill(self) -> None:
        pass  # TODO: диалог выбора файла

    def add_mcp_server(self) -> None:
        pass  # TODO


# ─── Главный класс приложения ─────────────────────────────────────────────────

class ContextAIApp:
    def __init__(self, cfg: dict, debug: bool = False):
        self.cfg = cfg
        self.debug = debug
        self.window: Optional[webview.Window] = None
        self.tray = None
        self.hotkey_thread: Optional[HotkeyThread] = None
        self.current_agent: Optional[agent_module.Agent] = None
        self.pinned = False
        self.needs_setup = False
        self.context_chips: dict[str, Any] = {}  # id -> ContextInfo
        self.source_hwnd = 0  # HWND окна, из которого вызвали утилиту
        self._js_queue: queue.Queue = queue.Queue()

    # ── Окно ─────────────────────────────────────────────────────────────────
    def create_window(self) -> None:
        ui_dir = cfg_module.APP_DIR / "ui"
        url = str(ui_dir / "index.html")
        self.window = webview.create_window(
            title="ContextAI",
            url=url,
            width=680,
            height=420,
            resizable=False,
            frameless=True,
            on_top=True,
            background_color="#00000000",
            js_api=JSBridge(self),
            hidden=True,
            min_size=(400, 200),
        )
        self.window.events.closed += self._on_window_closed
        if self.cfg.get("hide_on_focus_loss", True):
            self.window.events.blur += self._on_focus_loss

    def _on_window_closed(self) -> None:
        pass

    def _on_focus_loss(self) -> None:
        if not self.pinned:
            self.hide_window()

    def show_window(self) -> None:
        if self.window:
            self.window.show()
            self.window.move(
                self._center_x() - 340,
                self._center_y_top() - 210,
            )
            self._js("document.getElementById('prompt-input')?.focus()")

    def show_with_paths(self, paths: list[str]) -> None:
        """Показать окно с добавлением переданных файлов/папок в чипы контекста."""
        self.show_window()
        if not paths:
            return

        valid_paths = [str(Path(p).resolve()) for p in paths if Path(p).exists()]
        if not valid_paths:
            return

        chip_id = str(time.time_ns())
        count = len(valid_paths)
        summary = Path(valid_paths[0]).name if count == 1 else f"{count} файла(ов)"
        ctx_info = context_module.ContextInfo(
            type="files",
            summary=summary,
            items=valid_paths,
        )
        self.context_chips[chip_id] = ctx_info
        ctx_dict = {
            "id": chip_id,
            "type": "files",
            "summary": summary,
            "items": valid_paths,
            "truncated": False,
        }
        js_ctx = json.dumps(ctx_dict, ensure_ascii=False)

        def _push():
            time.sleep(0.15)
            self._js(f"window.onContext && window.onContext({js_ctx})")

        threading.Thread(target=_push, daemon=True).start()

    def hide_window(self) -> None:
        if self.window:
            self.window.hide()

    def _center_x(self) -> int:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            # Координаты монитора с активным окном
            return user32.GetSystemMetrics(0) // 2
        except Exception:
            return 680

    def _center_y_top(self) -> int:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            h = user32.GetSystemMetrics(1)
            return h // 4  # верхняя треть
        except Exception:
            return 200

    def _js(self, code: str) -> None:
        """Безопасный вызов JS."""
        if self.window:
            try:
                self.window.evaluate_js(code)
            except Exception as exc:
                logger.debug("JS eval error: %s", exc)

    # ── Хоткей ───────────────────────────────────────────────────────────────
    def on_hotkey(self) -> None:
        """Обработчик нажатия основного хоткея."""
        # Прогрев модели
        if self.current_agent is None:
            warmup_agent = agent_module.Agent(self.cfg)
            threading.Thread(
                target=warmup_agent.warmup, daemon=True
            ).start()

        # Захватываем контекст ДО показа окна
        with_screenshot = self.cfg.get("see_window_default", False)
        ctx_info = context_module.capture(self.cfg, with_screenshot)
        self.source_hwnd = ctx_info.hwnd

        chip_id = str(time.time_ns())
        self.context_chips[chip_id] = ctx_info

        # Показываем окно
        self.show_window()

        # Передаём контекст в UI (async через JS)
        ctx_dict = {
            "id": chip_id,
            "type": ctx_info.type,
            "summary": ctx_info.summary,
            "items": ctx_info.items,
            "truncated": ctx_info.truncated,
        }
        js_ctx = json.dumps(ctx_dict, ensure_ascii=False)
        self._js(f"window.onContext && window.onContext({js_ctx})")

    def on_hotkey_screenshot(self) -> None:
        """Хоткей скриншота (Ctrl+Alt+Shift+Space)."""
        ctx_info = context_module.capture(self.cfg, with_screenshot=True)
        self.source_hwnd = ctx_info.hwnd
        chip_id = str(time.time_ns())
        self.context_chips[chip_id] = ctx_info

        self.show_window()
        ctx_dict = {
            "id": chip_id,
            "type": ctx_info.type,
            "summary": ctx_info.summary,
        }
        self._js(f"window.onContext && window.onContext({json.dumps(ctx_dict)})")

    # ── Отправка сообщения ───────────────────────────────────────────────────
    def send_message(self, text: str, context_chips: list) -> None:
        """Запускаем агентный цикл в отдельном потоке."""
        if not text.strip():
            return

        # Подготавливаем messages для Ollama
        messages = self._build_messages(text, context_chips)

        self._js("window.onGenerationStart && window.onGenerationStart()")

        agent = agent_module.Agent(self.cfg)
        self.current_agent = agent

        token_buffer = []
        last_flush = [time.time()]

        def on_token(t: str):
            token_buffer.append(t)
            # Не чаще 30 раз в секунду
            if time.time() - last_flush[0] > 1/30:
                txt = "".join(token_buffer)
                token_buffer.clear()
                last_flush[0] = time.time()
                safe = json.dumps(txt, ensure_ascii=False)
                self._js(f"window.onToken && window.onToken({safe})")

        def on_think(t: str):
            safe = json.dumps(t, ensure_ascii=False)
            self._js(f"window.onThink && window.onThink({safe})")

        def on_tool_call(name: str, args: dict) -> dict:
            # Подтверждение через JS showConfirm
            fn_info = tools_module._REGISTRY.get(name)
            needs_confirm = fn_info[1] if fn_info else False
            is_destructive = fn_info[2] if fn_info else False

            confirm_cb = None
            if needs_confirm or is_destructive:
                def confirm_cb(msg: str) -> bool:
                    # Синхронный вызов JS из Python — ждём результата
                    result_holder = [None]
                    done = threading.Event()

                    def _ask():
                        try:
                            # Используем JS Promise через evaluate_js
                            safe_msg = json.dumps(msg, ensure_ascii=False)
                            self._js(
                                f"window.showConfirm({safe_msg}).then("
                                f"  r => window.pywebview.api._confirm_result(r)"
                                f")"
                            )
                        except Exception:
                            result_holder[0] = False
                            done.set()

                    # Регистрируем временный обработчик
                    self._pending_confirm_event = done
                    self._pending_confirm_result = result_holder
                    _ask()
                    done.wait(timeout=60)
                    return bool(result_holder[0])

            return tools_module.execute_tool(name, args, self.cfg, confirm_cb)

        def on_done(stats: dict):
            # Флашим оставшиеся токены
            if token_buffer:
                txt = "".join(token_buffer)
                token_buffer.clear()
                safe = json.dumps(txt, ensure_ascii=False)
                self._js(f"window.onToken && window.onToken({safe})")
            safe_stats = json.dumps(stats, ensure_ascii=False)
            self._js(f"window.onGenerationDone && window.onGenerationDone({safe_stats})")
            self.current_agent = None
            # Сохраняем в историю
            self._save_history(messages, stats)

        def on_error(msg: str):
            safe = json.dumps(msg, ensure_ascii=False)
            self._js(f"window.onGenerationError && window.onGenerationError({safe})")
            self.current_agent = None

        threading.Thread(
            target=agent.stream_chat,
            args=(messages, on_token, on_think, on_tool_call, on_done, on_error),
            daemon=True,
            name="agent-stream",
        ).start()

    def _confirm_result(self, result: bool) -> None:
        """Вызывается из JS когда пользователь нажал кнопку подтверждения."""
        if hasattr(self, "_pending_confirm_result") and self._pending_confirm_result:
            self._pending_confirm_result[0] = result
        if hasattr(self, "_pending_confirm_event") and self._pending_confirm_event:
            self._pending_confirm_event.set()

    def _build_messages(self, text: str, chips: list) -> list[dict]:
        """Строим список сообщений для Ollama."""
        messages = []

        # Системный промпт
        sys_prompt = self.cfg.get("system_prompt", cfg_module.DEFAULT_CONFIG["system_prompt"])
        messages.append({"role": "system", "content": sys_prompt})

        # Блок контекста
        ctx_blocks = []
        for chip in chips:
            if isinstance(chip, dict) and chip.get("type") != "none":
                info = context_module.ContextInfo(
                    type=chip.get("type", "none"),
                    summary=chip.get("summary", ""),
                    items=chip.get("items", []),
                )
                block = context_module.context_to_prompt_block(info)
                if block:
                    ctx_blocks.append(block)

        user_content: Any = text
        if ctx_blocks:
            context_str = "\n\n".join(ctx_blocks)
            user_content = f"{context_str}\n\n{text}"

        # Если есть скриншот — добавляем изображение
        screenshot_chip = next(
            (c for c in chips if isinstance(c, dict) and c.get("type") == "screenshot"),
            None
        )
        if screenshot_chip:
            chip_id = screenshot_chip.get("id")
            ctx_info = self.context_chips.get(chip_id)
            if ctx_info and hasattr(ctx_info, "screenshot_b64") and ctx_info.screenshot_b64:
                user_content = [
                    {"type": "text", "text": str(user_content)},
                    {"type": "image_url", "image_url": {
                        "url": f"data:image/png;base64,{ctx_info.screenshot_b64}"
                    }},
                ]

        messages.append({"role": "user", "content": user_content})
        return messages

    # ── Буфер/вставка ────────────────────────────────────────────────────────
    def paste_to_source_window(self, text: str) -> None:
        """Вставляем текст в исходное окно через буфер + Ctrl+V."""
        try:
            import win32clipboard
            import ctypes
            # Сохраняем буфер
            old = self._read_clipboard_text()
            # Ставим новый текст
            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(13, text)  # CF_UNICODETEXT
            win32clipboard.CloseClipboard()

            # Фокус на исходное окно
            if self.source_hwnd:
                ctypes.windll.user32.SetForegroundWindow(self.source_hwnd)
                time.sleep(0.05)

            # Ctrl+V
            user32 = ctypes.windll.user32
            VK_CONTROL, VK_V = 0x11, 0x56
            KEYEVENTF_KEYUP = 0x0002
            user32.keybd_event(VK_CONTROL, 0, 0, 0)
            user32.keybd_event(VK_V, 0, 0, 0)
            user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
            user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
            time.sleep(0.1)

            # Восстанавливаем буфер
            if old is not None:
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(13, old)
                win32clipboard.CloseClipboard()
        except Exception as exc:
            logger.error("paste_to_source_window: %s", exc)

    def replace_selection(self, text: str) -> None:
        """Заменяем выделение в исходном окне."""
        self.paste_to_source_window(text)

    def _read_clipboard_text(self) -> Optional[str]:
        try:
            import win32clipboard
            win32clipboard.OpenClipboard()
            try:
                return win32clipboard.GetClipboardData(13)
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            return None

    # ── Установка ─────────────────────────────────────────────────────────────
    def run_setup(self) -> None:
        """Запускает сценарий установки в фоновом потоке."""
        def progress(state: om.SetupState):
            data = {
                "steps": state.steps,
                "done": state.done,
                "error": state.error,
            }
            safe = json.dumps(data, ensure_ascii=False)
            self._js(f"window.onSetupProgress && window.onSetupProgress({safe})")

        def done(cfg: dict):
            self.cfg.update(cfg)
            logger.info("Установка завершена")

        def error(msg: str):
            logger.error("Ошибка установки: %s", msg)

        threading.Thread(
            target=om.run_setup,
            args=(self.cfg, progress, done, error),
            daemon=True,
            name="setup-thread",
        ).start()

    def open_settings_from_tray(self) -> None:
        self.show_window()
        self._js("openSettings && openSettings()")

    def quit(self) -> None:
        """Завершаем приложение: останавливаем Ollama, трей, окно."""
        logger.info("Завершение работы…")
        om.stop_server()
        if self.hotkey_thread:
            self.hotkey_thread.stop()
        if self.tray:
            self.tray.stop()
        if self.window:
            self.window.destroy()

    # ── История ───────────────────────────────────────────────────────────────
    def _save_history(self, messages: list, stats: dict) -> None:
        if not self.cfg.get("history_enabled", True):
            return
        try:
            import sqlite3
            conn = sqlite3.connect(str(cfg_module.HISTORY_DB))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS history "
                "(id INTEGER PRIMARY KEY, ts REAL, messages TEXT, stats TEXT)"
            )
            conn.execute(
                "INSERT INTO history (ts, messages, stats) VALUES (?, ?, ?)",
                (time.time(), json.dumps(messages, ensure_ascii=False),
                 json.dumps(stats, ensure_ascii=False)),
            )
            # Ограничиваем историю
            max_d = self.cfg.get("history_max_dialogs", 50)
            conn.execute(
                "DELETE FROM history WHERE id NOT IN "
                "(SELECT id FROM history ORDER BY ts DESC LIMIT ?)",
                (max_d,)
            )
            conn.commit()
            conn.close()
        except Exception as exc:
            logger.debug("Ошибка сохранения истории: %s", exc)


# ─── CLI-флаги ────────────────────────────────────────────────────────────────

def cli_selftest() -> int:
    """--selftest: запускаем проверки без UI."""
    import tests.test_core as tests
    return tests.run_all()


def cli_hardware() -> None:
    """--hardware: выводим найденное железо и профиль."""
    hw = hw_module.detect()
    profile = hw_module.choose_profile(hw)
    print(json.dumps({
        "hardware": {
            "gpu_name": hw.gpu.name,
            "vram_gb": round(hw.gpu.vram_total_mb / 1024, 2),
            "ram_gb": round(hw.ram_total_mb / 1024, 2),
            "cores": hw.physical_cores,
            "on_battery": hw.on_battery,
            "gpu_type": hw.gpu.gpu_type,
            "is_discrete": hw.gpu.is_discrete,
        },
        "profile": profile.to_dict(),
    }, ensure_ascii=False, indent=2))


def cli_no_ui(cfg: dict) -> None:
    """--no-ui: консольный чат."""
    try:
        import readline  # noqa
    except ImportError:
        pass
    print("ContextAI — консольный чат. Ctrl+C для выхода.")
    messages = [{"role": "system", "content": cfg.get("system_prompt", "")}]
    agent = agent_module.Agent(cfg)

    while True:
        try:
            user_input = input("Вы: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not user_input:
            continue
        messages.append({"role": "user", "content": user_input})

        def on_token(t): print(t, end="", flush=True)
        def on_think(t): print(f"\033[90m[думаю: {t}]\033[0m", end="", flush=True)
        def on_tool_call(n, a): return {"ok": True, "data": "mock"}
        def on_done(s): print(f"\n[{s.get('iterations', 0)} итер.]")
        def on_error(m): print(f"\nОшибка: {m}")

        agent.stream_chat(messages, on_token, on_think, on_tool_call, on_done, on_error)


def cli_setup_only(cfg: dict) -> bool:
    """--setup-only: только установка."""
    def progress(state: om.SetupState):
        for s in state.steps:
            icon = {"pending": "○", "running": "●", "done": "✓", "error": "✕"}.get(s["status"], "?")
            print(f"  {icon} {s['label']}")

    return om.run_setup(cfg, progress, None, lambda e: print(f"Ошибка: {e}"))


# ─── Точка входа ─────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="ContextAI")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--hardware", action="store_true")
    parser.add_argument("--no-ui", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("paths", nargs="*", help="Файлы или папки для контекста")
    args = parser.parse_args()

    setup_logging(args.debug)
    logger.info("ContextAI запускается")

    # CLI-только режимы (без UI и single-instance)
    if args.hardware:
        cli_hardware()
        return 0

    if args.selftest:
        return cli_selftest()

    # Загружаем конфиг
    cfg = cfg_module.load()

    # Заполняем белый список по умолчанию
    if not cfg.get("whitelist_roots"):
        cfg["whitelist_roots"] = cfg_module.get_whitelist_defaults()
        cfg_module.save(cfg)

    if args.setup_only:
        ok = cli_setup_only(cfg)
        return 0 if ok else 1

    if args.no_ui:
        cli_no_ui(cfg)
        return 0

    # Полноценный запуск с UI
    if not ensure_single_instance(args.paths):
        logger.info("Уже запущен — сигнализируем первому экземпляру")
        return 0

    app = ContextAIApp(cfg, debug=args.debug)

    # Проверяем нужен ли setup
    port = cfg.get("ollama_port", 11434)
    ver = om._query_server_version(port)
    has_server = ver and om.version_ok(ver)
    has_model = om.model_exists(cfg.get("model", "qwen3-vl:2b"), port) if has_server else False
    app.needs_setup = not (has_server and has_model)

    # Создаём трей
    setup_tray(app)

    # Фоновый наблюдатель флага второго экземпляра
    threading.Thread(target=_watch_show_flag, args=(app,), daemon=True).start()

    # Запускаем хоткей
    app.hotkey_thread = HotkeyThread(app)
    app.hotkey_thread.start()

    # Создаём и запускаем окно
    app.create_window()

    if app.needs_setup:
        # Запускаем установку после инициализации UI
        def _delayed_setup():
            time.sleep(0.5)  # Ждём готовности webview
            app.run_setup()
        threading.Thread(target=_delayed_setup, daemon=True).start()

    # Запускаем тихий фоновый check при повторных запусках
    if not app.needs_setup:
        def _bg_check():
            # Проверяем модель в фоне
            if not has_model:
                app.run_setup()
        threading.Thread(target=_bg_check, daemon=True).start()

        if args.paths:
            def _delayed_paths():
                time.sleep(0.8)
                app.show_with_paths(args.paths)
            threading.Thread(target=_delayed_paths, daemon=True).start()

    # Запуск pywebview (блокирующий вызов)
    webview.start(debug=args.debug)

    # Cleanup
    om.stop_server()
    logger.info("ContextAI завершён")
    return 0


if __name__ == "__main__":
    sys.exit(main())
