"""
app.py — вход: single-instance, трей, хоткей, окно, JS-мост, CLI-флаги.
"""
from __future__ import annotations

import argparse
import base64
import copy
import ctypes
import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
import queue
import winreg
from pathlib import Path
from typing import Any, Optional

# ─── Ранняя инициализация логирования ДО внешних импортов ────────────────────
_LOG_DIR = Path(__file__).resolve().parent / "data" / "logs"
try:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    from logging.handlers import RotatingFileHandler
    _early_fh = RotatingFileHandler(
        _LOG_DIR / "app.log",
        maxBytes=1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[_early_fh],
    )
except Exception:
    pass

logger = logging.getLogger("ContextAI")


def _encode_image_for_ollama(path: str, max_side: int = 1280) -> str:
    """Преобразовать выбранное изображение в компактный base64 JPEG для Ollama."""
    from PIL import Image, ImageOps

    source = Path(path)
    if source.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Размер изображения превышает 64 МБ")
    max_side = max(256, min(int(max_side), 4096))
    with Image.open(source) as opened:
        if opened.width * opened.height > 80_000_000:
            raise ValueError("Разрешение изображения превышает 80 мегапикселей")
        image = ImageOps.exif_transpose(opened)
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        if image.mode in ("RGBA", "LA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, "white")
            background.paste(rgba, mask=rgba.getchannel("A"))
            image = background
        else:
            image = image.convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=88, optimize=True)
    return base64.b64encode(buffer.getvalue()).decode("ascii")

import config as cfg_module  # лёгкий модуль: только stdlib

# ─── Быстрый путь второго экземпляра ─────────────────────────────────────────
# Клик в меню Проводника или повторный запуск при уже работающем ContextAI должен
# передать запрос первому экземпляру за десятки миллисекунд — до импорта
# webview/ollama/PIL (~1 с). Мьютекс захватывается здесь же, чтобы параллельные
# запуски (Проводник стартует по процессу на каждый выделенный файл) не стали
# первыми одновременно.
MUTEX_NAME = "Global\\ContextAI_SingleInstance"
SHOW_EVENT_NAME = "Local\\ContextAI_ShowWindow"
_CLI_ONLY_FLAGS = {"--doctor", "--selftest", "--setup-only", "--hardware", "--no-ui", "--help", "-h"}
_mutex_handle = None


def normalize_launch_path(arg: str) -> str:
    r"""
    Починить путь из командной строки Проводника. Для корня диска он
    подставляет "%V" → "I:\", а по правилам разбора argv в Windows пара \"
    означает кавычку: приходит 'I:"'. Возвращаем корень диска 'I:\'.
    """
    path = arg.strip()
    if path.endswith('"'):
        path = path.rstrip('"')
        if len(path) == 2 and path[1] == ":":
            path += "\\"
    if len(path) == 2 and path[1] == ":" and path[0].isalpha():
        path += "\\"  # "I:" — это текущая папка диска, а не корень
    return path


def parse_launch_args(argv: list[str]) -> dict:
    """Пути и действие из командной строки: [--run ID] [--tray] [--debug] [пути…]."""
    paths: list[str] = []
    run: str | None = None
    tray = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--run" and i + 1 < len(argv):
            run = argv[i + 1]
            i += 2
            continue
        if arg == "--tray":
            tray = True
        elif not arg.startswith("--"):
            paths.append(normalize_launch_path(arg))
        i += 1
    return {"paths": paths, "run": run, "tray": tray}


def post_launch_request(payload: dict) -> Path:
    """Положить запрос в очередь первого экземпляра и разбудить его событием."""
    inbox = cfg_module.IPC_DIR / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{os.getpid()}"
    tmp = inbox / f"{name}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    request_file = inbox / f"{name}.json"
    os.replace(tmp, request_file)
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        # Клик пользователя дал этому процессу право на передний план —
        # передаём его первому экземпляру, иначе окно может не получить фокус.
        user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        EVENT_MODIFY_STATE = 0x0002
        event = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
        if event:
            kernel32.SetEvent(event)
            kernel32.CloseHandle(event)
    except Exception:
        pass  # первый экземпляр всё равно проверяет очередь раз в секунду
    return request_file


LAUNCH_ACK_TIMEOUT = 2.5  # первый экземпляр опрашивает очередь не реже раза в секунду


def wait_for_launch_ack(request_file: Path, timeout: float = LAUNCH_ACK_TIMEOUT) -> bool:
    """True, если первый экземпляр забрал запрос из очереди."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not request_file.exists():
            return True
        time.sleep(0.05)
    return not request_file.exists()


def report_unanswered_launch(request_file: Path) -> None:
    """Запрос никто не забрал: убрать его и объяснить, почему окно не открылось."""
    try:
        request_file.unlink(missing_ok=True)
    except OSError:
        pass
    message = (
        "ContextAI уже запущен, но не отвечает на запрос из меню.\n\n"
        "Обычно это старая версия программы (dist\\ContextAI\\ContextAI.exe) или копия, "
        "запущенная от имени администратора. Закройте ContextAI через значок в трее "
        "(правый клик → выход) и повторите действие."
    )
    logger.warning("Запрос второго экземпляра не забран первым: %s", request_file.name)
    try:
        ctypes.windll.user32.MessageBoxW(None, message, "ContextAI", 0x30 | 0x40000)  # MB_ICONWARNING | MB_TOPMOST
    except Exception:
        pass


def _claim_single_instance() -> bool:
    """True — мы первый экземпляр (мьютекс наш), False — уже кто-то запущен."""
    global _mutex_handle
    if _mutex_handle:
        return True
    # use_last_error: иначе код ошибки может затереть сам ctypes.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, True, MUTEX_NAME)
    error = ctypes.get_last_error()
    if error == 183:  # ERROR_ALREADY_EXISTS
        if handle:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
        return False
    if not handle:
        # ERROR_ACCESS_DENIED (5): мьютекс уже создан процессом с другими
        # правами (например, запущенным от администратора) — он тоже «первый».
        logger.warning("CreateMutexW не удался (код %s) — считаем, что ContextAI уже запущен", error)
        return False
    _mutex_handle = handle
    return True


if __name__ == "__main__" and os.name == "nt" and not (_CLI_ONLY_FLAGS & set(sys.argv[1:])):
    try:
        if not _claim_single_instance():
            _launch = parse_launch_args(sys.argv[1:])
            if not _launch["tray"]:  # автозапуск при работающем экземпляре — просто выходим
                _request = post_launch_request({"paths": _launch["paths"], "run": _launch["run"]})
                if wait_for_launch_ack(_request):
                    logger.info("Уже запущен — запрос передан первому экземпляру")
                else:
                    report_unanswered_launch(_request)
            sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        logger.exception("Быстрая проверка единственного экземпляра не удалась")

import env_check

if "--doctor" in sys.argv:
    sys.exit(env_check.run_doctor())

# Защищенный импорт внешних зависимостей
try:
    import psutil  # noqa: F401 — проверка наличия зависимости
    import webview  # pywebview
    import pystray
    from PIL import Image, ImageDraw
    import win32api  # noqa: F401 — проверка наличия зависимости
    import win32con  # noqa: F401 — проверка наличия зависимости
    import win32clipboard  # noqa: F401 — проверка наличия зависимости
    import httpx  # noqa: F401 — проверка наличия зависимости
    import ollama  # noqa: F401 — проверка наличия зависимости
    import pydantic  # noqa: F401 — проверка наличия зависимости
    import send2trash  # noqa: F401 — проверка наличия зависимости
except ImportError as _import_err:
    _err_msg = (
        f"Критическая ошибка импорта зависимостей: {_import_err}\n"
        "Запустите: run.bat --doctor или pip install -r requirements.txt"
    )
    logger.critical(_err_msg)
    env_check.log_startup_error(_LOG_DIR, _err_msg)
    env_check.show_fatal_error_dialog("Ошибка запуска ContextAI", _err_msg)
    sys.exit(1)

import agent as agent_module
import context as context_module
import hardware as hw_module
import ollama_manager as om
import tools as tools_module

# ─── Настройка расширенного логирования (при --debug) ─────────────────────────

def setup_logging(debug: bool = False) -> None:
    cfg_module._ensure_dirs()
    handlers: list[logging.Handler] = []

    try:
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(
            cfg_module.LOG_DIR / "app.log",
            maxBytes=1024 * 1024,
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
        force=True,
    )

# ─── Single-Instance через именованный мьютекс ────────────────────────────────

MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT = 420, 170
IDLE_WINDOW_WIDTH = 680
IDLE_WINDOW_HEIGHT = 230  # строка запроса + быстрые команды; под ответ окно растёт само
WINDOW_BACKGROUND_COLOR = "#FFFFFF"  # pywebview принимает только формат #RRGGBB
LAUNCH_BURST_SECONDS = 0.15  # Проводник запускает по процессу на файл — собираем их вместе


# Глаголы «разложить по папкам» в разных формах: маленькая модель сама
# инструмент почти не вызывает, поэтому явный запрос выполняем без неё.
_SORT_VERBS = (
    "сортир", "рассорт", "разлож", "раскид", "раскла", "распредел", "разнес", "разнёс",
    "разбер", "разобра", "упорядоч", "рассов", "разгрупп", "сгрупп", "организ",
    "sort", "organize", "organise",
)
_SORT_TARGET_HINTS = ("по папк", "по своим", "по отдельн", "в папк", "в отдельн", "каждый файл", "по тип", "по расширен", "по категор")
_PER_FILE_HINTS = (
    "кажд", "отдельн", "по своим папк", "свою папк", "своей папк", "своим папк",
    "именем файла", "имени файла", "имя файла", "названием файла", "названию файла", "per file",
)
_SUMMARY_HINTS = ("самер", "саммари", "summary", "сводк", "описан")


def detect_sort_request(text: str) -> Optional[dict]:
    """
    Явная просьба разложить файлы по папкам → параметры sort_files_by_type.
    None, если это не просьба о сортировке.
    """
    request = text.casefold().replace("ё", "е")
    has_verb = any(verb.replace("ё", "е") in request for verb in _SORT_VERBS)
    if not has_verb:
        return None
    # «организуй встречу» — не сортировка: для общих глаголов нужна подсказка «по папкам».
    weak_verbs = ("организ", "organize", "organise", "сгрупп")
    strong = any(v in request for v in _SORT_VERBS if v not in weak_verbs)
    if not strong and not any(h in request for h in _SORT_TARGET_HINTS):
        return None
    return {
        "per_file": any(h in request for h in _PER_FILE_HINTS),
        "create_summary": any(h in request for h in _SUMMARY_HINTS),
    }


def find_folder_in_text(text: str) -> Optional[str]:
    """Путь к существующей папке, написанный прямо в запросе (C:\…), без хвоста фразы."""
    import re
    for match in re.finditer(r'[A-Za-z]:\\[^\n"<>|?*]*', text):
        candidate = match.group(0).rstrip(" .,;:!»")
        words = candidate.split(" ")
        # Путь может содержать пробелы: укорачиваем по словам, пока не найдём папку.
        for end in range(len(words), 0, -1):
            path = " ".join(words[:end]).rstrip(" .,;:!»")
            try:
                if path and Path(path).is_dir():
                    return str(Path(path).resolve())
            except OSError:
                continue
    return None


# Инструменты, для которых доступна кнопка «Выполнить все» (только создание).
CREATION_TOOLS = frozenset({"create_folder", "create_folders", "write_text_file"})


def context_budget_chars(cfg: dict) -> int:
    """
    Сколько символов содержимого файлов класть в запрос: около трети окна
    контекста модели (≈3 символа на токен), но не больше 24 000.
    """
    try:
        num_ctx = int((cfg.get("profile") or {}).get("num_ctx") or cfg.get("num_ctx") or 8192)
    except (TypeError, ValueError):
        num_ctx = 8192
    return max(3_000, min(24_000, num_ctx))


def autostart_command() -> str:
    """Команда автозапуска: в трей, без окна и без консоли."""
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([sys.executable, "--tray"])
    interpreter = Path(sys.executable)
    pythonw = interpreter.with_name("pythonw.exe")
    if pythonw.exists():
        interpreter = pythonw
    return subprocess.list2cmdline([str(interpreter), str(Path(__file__).resolve()), "--tray"])


def ensure_single_instance(paths: list[str] | None = None, run: str | None = None) -> bool:
    """
    True, если мы первый экземпляр. Иначе передаём пути/действие первому и
    возвращаем False. Обычно это уже сделал быстрый путь в начале модуля.
    """
    if _claim_single_instance():
        return True
    _signal_existing_instance(paths, run)
    return False


def _signal_existing_instance(paths: list[str] | None = None, run: str | None = None) -> None:
    """Передать запрос первому экземпляру (очередь + событие)."""
    try:
        post_launch_request({"paths": list(paths or []), "run": run})
    except Exception:
        logger.exception("Не удалось передать запрос первому экземпляру")


def drain_launch_requests() -> list[dict]:
    """Забрать все запросы из очереди (включая устаревший show_window.flag)."""
    requests: list[dict] = []
    inbox = cfg_module.IPC_DIR / "inbox"
    files = sorted(inbox.glob("*.json")) if inbox.exists() else []
    legacy = cfg_module.SHOW_FLAG_FILE
    if legacy.exists():
        files.append(legacy)
    for file in files:
        try:
            content = file.read_text(encoding="utf-8").strip()
            data = json.loads(content) if content else {}
        except Exception:
            data = {}
        try:
            file.unlink(missing_ok=True)
        except OSError:
            continue  # файл ещё пишется/занят — заберём на следующем круге
        if isinstance(data, dict):
            requests.append(data)
        else:
            requests.append({})
    return requests


def merge_launch_requests(requests: list[dict]) -> dict:
    """Объединить пачку запросов: пути без повторов, последнее действие."""
    paths: list[str] = []
    run = None
    for request in requests:
        for path in request.get("paths") or []:
            if isinstance(path, str) and path not in paths:
                paths.append(path)
        if request.get("run"):
            run = str(request["run"])
    return {"paths": paths, "run": run}


def _watch_show_flag(app: "ContextAIApp") -> None:
    """Фоновый поток: ждём событие от второго экземпляра и выполняем запросы."""
    kernel32 = ctypes.windll.kernel32
    event = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)  # авто-сброс
    while True:
        try:
            if event:
                kernel32.WaitForSingleObject(event, 1000)
            else:
                time.sleep(0.3)
            requests = drain_launch_requests()
            if not requests:
                continue
            # Окно показываем сразу, а пути от «пачки» процессов собираем чуть позже.
            app.show_window()
            time.sleep(LAUNCH_BURST_SECONDS)
            requests += drain_launch_requests()
            merged = merge_launch_requests(requests)
            app.handle_launch_request(merged["paths"], merged["run"])
        except Exception:
            logger.exception("Ошибка обработки запроса второго экземпляра")
            time.sleep(0.3)


# ─── Хоткей через RegisterHotKey ─────────────────────────────────────────────

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

VK_SPACE = 0x20
# Имена — как в KeyboardEvent.code (в нижнем регистре) плюс сами символы.
VK_MAP = {
    "space": 0x20, " ": 0x20, "enter": 0x0D, "tab": 0x09, "backspace": 0x08,
    "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22,
    "arrowleft": 0x25, "arrowup": 0x26, "arrowright": 0x27, "arrowdown": 0x28,
    "pause": 0x13, "printscreen": 0x2C,
    # OEM-клавиши: ord() у этих символов совпадает с другими VK (',' = 0x2C = PrintScreen).
    "semicolon": 0xBA, ";": 0xBA, "equal": 0xBB, "=": 0xBB,
    "comma": 0xBC, ",": 0xBC, "minus": 0xBD, "-": 0xBD,
    "period": 0xBE, ".": 0xBE, "slash": 0xBF, "/": 0xBF,
    "backquote": 0xC0, "`": 0xC0, "bracketleft": 0xDB, "[": 0xDB,
    "backslash": 0xDC, "\\": 0xDC, "bracketright": 0xDD, "]": 0xDD,
    "quote": 0xDE, "'": 0xDE,
}
VK_MAP.update({f"f{i}": 0x70 + i - 1 for i in range(1, 25)})
VK_MAP.update({f"numpad{i}": 0x60 + i for i in range(10)})

WM_HOTKEY = 0x0312
DEFAULT_HOTKEY = {"modifiers": ["ctrl", "alt"], "key": "space"}
DEFAULT_HOTKEY_SCREENSHOT = {"modifiers": ["ctrl", "alt", "shift"], "key": "space"}


def _vk_code(key: str) -> int | None:
    """VK-код клавиши или None, если клавиша не поддерживается."""
    k = str(key or "").lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1 and ("a" <= k <= "z" or "0" <= k <= "9"):
        return ord(k.upper())
    return None


def validate_hotkey(mods: Any, key: Any) -> str | None:
    """Текст ошибки, если сочетание нельзя регистрировать глобально, иначе None."""
    if not isinstance(mods, list) or not all(m in ("ctrl", "alt", "shift") for m in mods):
        return "Некорректные модификаторы"
    if "ctrl" not in mods and "alt" not in mods:
        return "Нужен модификатор Ctrl или Alt: без него клавиша перехватывается во всех программах"
    if _vk_code(key) is None:
        return f"Клавиша {key!r} не поддерживается"
    return None


def describe_hotkey(hk: dict) -> str:
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift"}
    key = str(hk.get("key", "space"))
    key_label = "Space" if key in ("space", " ") else key.upper() if len(key) == 1 else key.capitalize()
    return "+".join([names.get(m, m) for m in hk.get("modifiers", [])] + [key_label])


def _effective_hotkey(hk: Any, default: dict) -> dict:
    if isinstance(hk, dict) and validate_hotkey(hk.get("modifiers"), hk.get("key")) is None:
        return hk
    if hk != default:
        logger.warning("Некорректная горячая клавиша %r, используется %s", hk, describe_hotkey(default))
    return default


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
        self._thread_id: int = 0
        self.registration_ready = threading.Event()

    def run(self) -> None:
        try:
            user32 = ctypes.windll.user32
            self._thread_id = threading.get_native_id()
            self._register_hotkeys(user32)
        except Exception as exc:
            self.app.hotkey_registered = False
            self.app.hotkey_error = f"Ошибка запуска обработчика горячих клавиш: {exc}"
            logger.exception(self.app.hotkey_error)
            self.registration_ready.set()
            return

        self.registration_ready.set()
        msg = ctypes.wintypes.MSG()
        try:
            while self._running:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    hid = msg.wParam
                    if hid == 1:
                        self.app.on_hotkey()
                    elif hid == 2:
                        self.app.on_hotkey_screenshot()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            try:
                user32.UnregisterHotKey(None, 1)
                user32.UnregisterHotKey(None, 2)
                logger.info("Хоткеи успешно освобождены")
            except Exception as exc:
                logger.debug("Ошибка освобождения хоткеев: %s", exc)

    def _register_hotkeys(self, user32) -> None:
        cfg = self.app.cfg
        hk = _effective_hotkey(cfg.get("hotkey"), DEFAULT_HOTKEY)
        hk_label = describe_hotkey(hk)
        mods = _mods_flags(hk["modifiers"])
        vk = _vk_code(hk["key"])
        kernel32 = ctypes.windll.kernel32
        get_last_error = getattr(user32, "GetLastError", None)
        if not callable(get_last_error):
            kernel32.SetLastError(0)
        if not user32.RegisterHotKey(None, 1, mods, vk):
            err = get_last_error() if callable(get_last_error) else kernel32.GetLastError()
            reason = (
                "Комбинация уже занята другим приложением."
                if err == 1409
                else "Проверьте комбинацию и разрешения приложения."
            )
            err_msg = f"Не удалось зарегистрировать основной хоткей {hk_label} (код ошибки Win32: {err}). {reason}"
            logger.warning(err_msg)
            self.app.hotkey_registered = False
            self.app.hotkey_error = err_msg
        else:
            self.app.hotkey_registered = True
            self.app.hotkey_error = None
            logger.info("Основной хоткей %s успешно зарегистрирован", hk_label)

        hk2 = _effective_hotkey(cfg.get("hotkey_screenshot"), DEFAULT_HOTKEY_SCREENSHOT)
        mods2 = _mods_flags(hk2["modifiers"])
        vk2 = _vk_code(hk2["key"])
        if not callable(get_last_error):
            kernel32.SetLastError(0)
        if not user32.RegisterHotKey(None, 2, mods2, vk2):
            err2 = get_last_error() if callable(get_last_error) else kernel32.GetLastError()
            logger.warning("Не удалось зарегистрировать хоткей скриншота (код %s)", err2)
        else:
            logger.info("Хоткей скриншота успешно зарегистрирован")

        self.registration_ready.set()

    def stop(self) -> None:
        self._running = False
        if self._thread_id:
            try:
                WM_QUIT = 0x0012
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass


# ─── Трей ─────────────────────────────────────────────────────────────────────

def _make_tray_icon() -> "Image.Image":
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, 60, 60], fill="#0071e3")
    draw.text((20, 18), "AI", fill="white")
    return img


def setup_tray(app: "ContextAIApp") -> None:
    icon_img = _make_tray_icon()

    def _show_action():
        app.show_window()

    menu_items = [
        pystray.MenuItem("ContextAI", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Показать окно ContextAI", _show_action, default=True),
    ]

    menu_items.extend([
        pystray.MenuItem("Настройки", lambda: app.open_settings_from_tray()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", lambda: app.quit()),
    ])

    menu = pystray.Menu(*menu_items)
    app.tray = pystray.Icon("ContextAI", icon_img, "ContextAI", menu)
    threading.Thread(target=app.tray.run, daemon=True, name="tray").start()


# ─── JS API (мост Python ↔ JS) ───────────────────────────────────────────────

class JSBridge:
    """Методы этого класса доступны из JS через window.pywebview.api.*"""

    def __init__(self, app: "ContextAIApp"):
        self.app = app
        # pywebview recursively inspects non-callable attributes to expose API
        # methods. ContextAIApp contains native COM/WebView objects; keep it
        # internal to avoid traversing COM properties off the UI thread.
        self.app._serializable = False

    def get_initial_state(self) -> dict:
        app = self.app
        cfg = app.cfg
        caps = cfg.get("capabilities", {})
        wl = cfg.get("whitelist_roots") or cfg_module.get_whitelist_defaults()
        app.ui_ready.set()
        notice, app.startup_notice = app.startup_notice, None
        return {
            "startup_notice": notice,
            "model": cfg.get("model", "qwen3-vl:2b"),
            "animations": cfg.get("animations", True),
            "theme": cfg.get("theme", "system"),
            "deep_thinking": cfg.get("deep_thinking", False),
            "see_window_default": cfg.get("see_window_default", False),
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

    def confirm_action(self, approved: Any, confirm_id: int | None = None) -> None:
        """Получить решение из диалога подтверждения: true / false / "all"."""
        self.app._confirm_result("all" if approved == "all" else bool(approved), confirm_id)

    def set_deep_thinking(self, enabled: bool) -> dict:
        self.app.cfg["deep_thinking"] = bool(enabled)
        cfg_module.save(self.app.cfg)
        return {"ok": True, "enabled": bool(enabled)}

    def set_see_window(self, enabled: bool) -> dict:
        self.app.cfg["see_window_default"] = bool(enabled)
        cfg_module.save(self.app.cfg)
        return {"ok": True, "enabled": bool(enabled)}

    def set_pinned(self, pinned: bool) -> None:
        self.app.pinned = pinned

    def hide_window(self) -> None:
        if not self.app.pinned:
            self.app.hide_window()

    def on_window_blur(self) -> None:
        """Обработчик blur от WebView: у pywebview нет события events.blur."""
        if self.app.cfg.get("hide_on_focus_loss", True) and not self.app.pinned:
            self.app.hide_window()

    def resize_window(self, width: int, height: int) -> None:
        """Изменить размер безрамочного окна из его пользовательской ручки."""
        self.app.resize_window(width, height)

    def get_window_position(self) -> dict[str, int]:
        return self.app.get_window_position()

    def move_window(self, x: int, y: int) -> None:
        self.app.move_window(x, y)

    def retry_setup(self) -> None:
        self.app.run_setup()

    def get_settings(self) -> dict:
        settings = dict(self.app.cfg)
        try:
            import context_menu
            settings["context_menu_enabled"] = context_menu.check_status(
                quick_commands=self.app.cfg.get("quick_commands", [])
            )["all_installed"]
        except Exception:
            logger.exception("Не удалось проверить контекстное меню Проводника")
        return settings

    def get_extension_status(self) -> dict:
        import extensions
        return extensions.get_extension_status()

    def choose_extension_library_folder(self) -> dict:
        if not self.app.window:
            return {"status": "cancelled"}
        try:
            selected = self.app.window.create_file_dialog(webview.FileDialog.FOLDER)
            if isinstance(selected, (list, tuple)):
                selected = selected[0] if selected else None
            return {"status": "selected", "path": str(selected)} if selected else {"status": "cancelled"}
        except Exception as exc:
            logger.exception("Не удалось выбрать папку библиотеки расширений")
            return {"status": "error", "error": str(exc)}

    def set_setting(self, key: str, value: Any) -> dict:
        if key == "extension_library_path" and not Path(str(value)).expanduser().is_dir():
            return {"ok": False, "error": "Указанная папка не найдена"}
        previous_cfg = copy.deepcopy(self.app.cfg)
        self.app.cfg[key] = value
        try:
            if key == "autostart":
                self.app.set_autostart(bool(value))
            elif key == "context_menu_enabled":
                import context_menu
                commands = self.app.cfg.get("quick_commands", [])
                if bool(value):
                    ok, _ = context_menu.install(quick_commands=commands)
                else:
                    ok, _ = context_menu.uninstall(quick_commands=previous_cfg.get("quick_commands", []))
                if not ok:
                    if bool(value):
                        context_menu.uninstall(quick_commands=commands)
                    raise RuntimeError("Не удалось полностью изменить контекстное меню Проводника")
            elif key == "quick_commands":
                # Подменю Проводника строится из команд с menu=True — обновляем его.
                import context_menu
                old = previous_cfg.get("quick_commands", [])
                if context_menu.check_status(quick_commands=old)["installed_count"]:
                    context_menu.install(quick_commands=value)
            if key == "auto_hardware":
                self.app.apply_hardware_mode("auto" if value else "manual")
            elif key == "hardware_mode":
                self.app.apply_hardware_mode(str(value))
            elif key in {"num_ctx", "keep_alive"} and not self.app.cfg.get("auto_hardware", True):
                profile = dict(self.app.cfg.get("profile", {}))
                profile[key] = value
                self.app.cfg["profile"] = profile
            cfg_module.save(self.app.cfg)
            if key == "animations":
                self.app._js(f"window.applyAnimationPreference && window.applyAnimationPreference({json.dumps(bool(value))})")
            return {"ok": True, "key": key, "value": value}
        except Exception as exc:
            self.app.cfg.clear()
            self.app.cfg.update(previous_cfg)
            try:
                cfg_module.save(self.app.cfg)
            except Exception:
                logger.exception("Не удалось откатить настройку %s", key)
            logger.exception("Не удалось применить настройку %s", key)
            return {"ok": False, "error": str(exc)}

    def reset_system_prompt(self) -> str:
        default = cfg_module.DEFAULT_CONFIG["system_prompt"]
        self.app.cfg["system_prompt"] = default
        cfg_module.save(self.app.cfg)
        return default

    def set_model(self, model: str) -> dict:
        self.app.cfg["model"] = model
        caps = om.get_capabilities(model, self.app.cfg.get("ollama_port", 11434))
        self.app.cfg["capabilities"] = caps
        cfg_module.save(self.app.cfg)
        self.app._js(f"window.updateModelCapabilities && window.updateModelCapabilities({json.dumps(caps)})")
        return {"ok": True, "model": model, "capabilities": caps}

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

    def delete_model(self, model: str) -> bool:
        port = self.app.cfg.get("ollama_port", 11434)
        return om.delete_model(model, port)

    def import_gguf(self) -> dict:
        path = self.app.choose_file(("Файлы GGUF (*.gguf)",))
        return {"status": "selected", "path": path} if path else {"status": "cancelled"}

    def confirm_import_gguf(self, gguf_path: str, model_name: str) -> None:
        source = Path(gguf_path).expanduser().resolve()
        if source.suffix.lower() != ".gguf" or not source.is_file():
            self.app._toast("Выберите существующий файл .gguf")
            return
        name = model_name.strip()
        if not name or any(ch.isspace() for ch in name):
            self.app._toast("Укажите имя модели без пробелов")
            return

        def run():
            ok = om.import_gguf(str(source), name, self.app.cfg.get("ollama_port", 11434))
            self.app._toast(f"Модель {name} импортирована" if ok else f"Не удалось импортировать {name}")
        threading.Thread(target=run, daemon=True, name="gguf-import").start()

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
            profile_data = result["profile"].to_dict()
            mode = self.app.cfg.get("hardware_mode", "auto")
            if mode == "eco":
                profile_data["num_ctx"] = min(int(profile_data.get("num_ctx", 4096)), 4096)
                profile_data["keep_alive"] = "2m" if hw.on_battery else "5m"
            elif mode == "max":
                profile_data["num_ctx"] = min(int(profile_data.get("num_ctx", 4096)), 4096) if hw.on_battery else 32768
                profile_data["keep_alive"] = "2m" if hw.on_battery else "60m"
            self.app.cfg["profile"] = profile_data
            self.app.cfg["num_ctx"] = profile_data.get("num_ctx", self.app.cfg.get("num_ctx", 8192))
            self.app.cfg["keep_alive"] = profile_data.get("keep_alive", self.app.cfg.get("keep_alive", "10m"))
            self.app.cfg["hw_speed"] = result["tokens_per_sec"]
            cfg_module.save(self.app.cfg)
            msg = f"Готово: {result['tokens_per_sec']} ток/с"
            self.app._js(f"showToast({json.dumps(msg)})")
        threading.Thread(target=run, daemon=True).start()

    def set_hotkey(self, mods: list, key: str) -> dict:
        if not self.app.cfg.get("hotkeys_enabled", False):
            return {"ok": False, "error": "Глобальные горячие клавиши отключены (hotkeys_enabled в config.json)."}
        error = validate_hotkey(mods, key)
        if error:
            return {"ok": False, "error": error}
        self.app.cfg["hotkey"] = {"modifiers": list(mods), "key": str(key).lower()}
        cfg_module.save(self.app.cfg)
        # Перезапускаем хоткей. Старый поток должен успеть вызвать
        # UnregisterHotKey, иначе новая регистрация получит ошибку 1409.
        old_thread = self.app.hotkey_thread
        if old_thread:
            old_thread.stop()
            old_thread.join(timeout=2.0)
        new_thread = HotkeyThread(self.app)
        self.app.hotkey_thread = new_thread
        new_thread.start()
        new_thread.registration_ready.wait(timeout=5.0)
        if not self.app.hotkey_registered:
            return {"ok": False, "error": self.app.hotkey_error or "Не удалось зарегистрировать горячую клавишу"}
        return {"ok": True, "hotkey": describe_hotkey(self.app.cfg["hotkey"])}

    def remove_context(self, chip_id: str) -> None:
        self.app.context_chips.pop(chip_id, None)

    def quick_command(self, idx: int) -> dict:
        cmds = self.app.cfg.get("quick_commands", [])
        if not isinstance(idx, int) or not 0 <= idx < len(cmds):
            return {"ok": False, "error": "Быстрая команда не найдена."}
        return self.app.run_quick_command(cmds[idx], list(self.app.context_chips.items()))

    def save_response(self, text: str) -> dict:
        """«Сохранить»: записать ответ в Markdown-файл рядом с исходными файлами."""
        return self.app.save_response(text)

    def paste_to_source_window(self, text: str) -> None:
        self.app.paste_to_source_window(text)

    def replace_selection(self, text: str) -> None:
        self.app.replace_selection(text)

    def clear_history(self) -> None:
        try:
            cfg_module.HISTORY_DB.unlink(missing_ok=True)
            self.app._toast("История очищена")
        except Exception as exc:
            logger.exception("Не удалось очистить историю")
            self.app._toast(f"Не удалось очистить историю: {exc}")

    def add_skill(self) -> dict:
        path = self.app.choose_file(("Скилы (*.py;*.md)", "Python (*.py)", "Markdown (*.md)", "Все файлы (*.*)"))
        if not path:
            return {"status": "cancelled"}
        source = Path(path).resolve()
        ext = source.suffix.lower()
        if ext not in (".py", ".md") or not source.is_file():
            return {"status": "error", "error": "Поддерживаются только файлы скилов .py или .md"}
        try:
            import extensions
            sha = extensions._compute_sha256(source)
        except Exception as exc:
            return {"status": "error", "error": str(exc)}
        kind = "prompt_skill" if ext == ".md" else "skill"
        name = source.stem if (ext != ".md" or source.stem.casefold() != "skill") else source.parent.name
        return {"status": "confirm", "path": str(source), "sha256": sha, "name": name, "kind": kind, "ext": ext}

    def confirm_skill_import(self, source_path: str, sha256: str, approved: bool) -> dict:
        if not approved:
            return {"ok": False, "error": "Импорт отменён"}
        import extensions
        source = Path(source_path).resolve()
        ext = source.suffix.lower()
        if ext not in (".py", ".md") or not source.is_file():
            return {"ok": False, "error": "Файл скила не найден"}
        if extensions._compute_sha256(source) != sha256:
            return {"ok": False, "error": "Файл изменился после подтверждения. Выберите его заново."}

        # ── Импорт Markdown-скила (Prompt Skill) ─────────────────────────────
        if ext == ".md":
            import extension_library
            cfg_module.PROMPT_SKILLS_DIR.mkdir(parents=True, exist_ok=True)
            if source.stat().st_size > 2 * 1024 * 1024:
                return {"ok": False, "error": "Файл инструкции (.md) слишком большой (максимум 2 МБ)"}

            base_name = source.stem if source.stem.casefold() != "skill" else source.parent.name
            base = extension_library._slug(base_name)
            target_dir = cfg_module.PROMPT_SKILLS_DIR / base
            suffix = 2
            while target_dir.exists():
                target_dir = cfg_module.PROMPT_SKILLS_DIR / f"{base}_{suffix}"
                suffix += 1

            target_dir.mkdir(parents=True, exist_ok=False)
            import shutil
            # Если это SKILL.md внутри папки скила, копируем файлы папки; иначе один .md файл
            if source.name.casefold() == "skill.md" and source.parent != source.parent.parent:
                for entry in source.parent.rglob("*"):
                    if entry.is_file() and not entry.is_symlink():
                        try:
                            rel = entry.relative_to(source.parent)
                            dest_file = target_dir / rel
                            dest_file.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(entry, dest_file)
                        except Exception:
                            pass
            else:
                shutil.copy2(source, target_dir / "SKILL.md")

            record = {"name": base_name, "folder": target_dir.name, "enabled": True}
            prompt_skills = [x for x in self.app.cfg.get("prompt_skills", []) if x.get("folder") != target_dir.name]
            prompt_skills.append(record)
            self.app.cfg["prompt_skills"] = prompt_skills
            cfg_module.save(self.app.cfg)
            self.app._js("window.refreshSettings && window.refreshSettings()")
            return {"ok": True, "kind": "prompt_skill", "name": base_name, "folder": target_dir.name}

        # ── Импорт Python-скила (Code Tool) ──────────────────────────────────
        cfg_module.SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        if source.stat().st_size > 1024 * 1024:
            return {"ok": False, "error": "Файл скила слишком большой (максимум 1 МБ)"}
        target = cfg_module.SKILLS_DIR / source.name
        old_contents = target.read_bytes() if target.exists() and target.resolve() != source else None
        if target.resolve() != source:
            import shutil
            staged = target.with_name(target.name + ".importing")
            try:
                shutil.copy2(source, staged)
                os.replace(staged, target)
            finally:
                staged.unlink(missing_ok=True)
        record = {"name": target.stem, "file": target.name, "sha256": sha256, "enabled": True}
        skills = [x for x in self.app.cfg.get("skills", []) if x.get("file") != target.name]
        skills.append(record)
        confirmed = {str(target): sha256}
        ok, current_hash, schemas = extensions.load_skill(target, confirmed)
        if not ok:
            if old_contents is not None:
                target.write_bytes(old_contents)
            elif target.exists() and target.resolve() != source:
                target.unlink(missing_ok=True)
            return {"ok": False, "error": f"Скил не загрузился ({current_hash})"}
        self.app.cfg["skills"] = skills
        cfg_module.save(self.app.cfg)
        self.app._js("window.refreshSettings && window.refreshSettings()")
        return {"ok": True, "kind": "skill", "tools": len(schemas), "name": target.stem}

    def add_mcp_server(self, name: str, command: str = "", args_json: str = "[]", url: str = "") -> None:
        try:
            import extensions
            args = json.loads(args_json or "[]")
            if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
                raise ValueError("Аргументы должны быть JSON-массивом строк")
            name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name.strip())
            url = url.strip()
            if not name or (not url and not command.strip()):
                raise ValueError("Укажите имя и команду или HTTP URL MCP-сервера")
            server = {"name": name, "command": command.strip(), "args": args, "enabled": True}
            if url:
                server["url"] = url
            self.app._toast(f"Подключение к MCP {name}…")

            def run():
                result = extensions.connect_mcp_server(server)
                if result.get("ok"):
                    servers = [s for s in self.app.cfg.get("mcp_servers", []) if s.get("name") != name]
                    servers.append(server)
                    self.app.cfg["mcp_servers"] = servers
                    cfg_module.save(self.app.cfg)
                    self.app._toast(f"MCP {name}: подключено, инструментов {result.get('tools', 0)}")
                    self.app._js("window.refreshSettings && window.refreshSettings()")
                else:
                    self.app._toast(f"Не удалось подключить {name}: {result.get('error', 'ошибка')}")
            threading.Thread(target=run, daemon=True, name=f"mcp-{name}").start()
        except Exception as exc:
            self.app._toast(f"Параметры MCP некорректны: {exc}")

    def set_extension_enabled(self, kind: str, name: str, enabled: bool) -> dict:
        import extensions
        enabled = bool(enabled)
        if kind == "prompt_skill":
            item = next((x for x in self.app.cfg.get("prompt_skills", [])
                         if x.get("name") == name or x.get("folder") == name), None)
            if not item:
                return {"ok": False, "error": "Инструкция-скил не найдена"}
            item["enabled"] = enabled
            cfg_module.save(self.app.cfg)
            return {"ok": True, "enabled": enabled}
        if kind == "skill":
            skills = self.app.cfg.get("skills", [])
            item = next((x for x in skills if x.get("name") == name or Path(x.get("file", "")).stem == name), None)
            if not item:
                return {"ok": False, "error": "Скил не найден"}
            if enabled:
                path = (cfg_module.SKILLS_DIR / item.get("file", "")).resolve()
                if path.parent != cfg_module.SKILLS_DIR.resolve() or not path.is_file():
                    return {"ok": False, "error": "Файл скила не найден в папке приложения"}
                ok, digest, schemas = extensions.load_skill(path, {str(path): item.get("sha256", "")})
                if not ok:
                    return {"ok": False, "error": "Файл изменён или скил содержит ошибку; импортируйте его повторно"}
            else:
                extensions.unload_skill(item.get("file", name))
            item["enabled"] = enabled
            cfg_module.save(self.app.cfg)
            return {"ok": True, "enabled": enabled}
        if kind != "mcp":
            return {"ok": False, "error": "Неизвестный тип расширения"}
        server = next((x for x in self.app.cfg.get("mcp_servers", []) if x.get("name") == name), None)
        if not server:
            return {"ok": False, "error": "MCP-сервер не найден"}
        if not enabled:
            try:
                extensions.disconnect_mcp_server(name)
            except Exception:
                logger.exception("Ошибка отключения MCP %s", name)
            server["enabled"] = False
            cfg_module.save(self.app.cfg)
            return {"ok": True, "enabled": False}

        self.app._toast(f"Подключение к MCP {name}…")
        def run():
            result = extensions.connect_mcp_server(server)
            if result.get("ok"):
                server["enabled"] = True
                cfg_module.save(self.app.cfg)
                self.app._toast(f"MCP {name}: подключено")
            else:
                self.app._toast(f"Не удалось подключить {name}: {result.get('error', 'ошибка')}")
            self.app._js("window.refreshSettings && window.refreshSettings()")
        threading.Thread(target=run, daemon=True, name=f"mcp-enable-{name}").start()
        return {"ok": True, "pending": True}

    def remove_extension(self, kind: str, name: str) -> dict:
        import extensions
        if kind == "skill":
            skills = self.app.cfg.get("skills", [])
            item = next((x for x in skills if x.get("name") == name or Path(x.get("file", "")).stem == name), None)
            if not item:
                return {"ok": False, "error": "Скил не найден"}
            extensions.unload_skill(item.get("file", name))
            self.app.cfg["skills"] = [x for x in skills if x is not item]
        elif kind == "prompt_skill":
            installed = self.app.cfg.get("prompt_skills", [])
            item = next((x for x in installed if x.get("name") == name or x.get("folder") == name), None)
            if not item:
                return {"ok": False, "error": "Инструкция-скил не найдена"}
            self.app.cfg["prompt_skills"] = [x for x in installed if x is not item]
            folder = (cfg_module.PROMPT_SKILLS_DIR / item.get("folder", "")).resolve()
            if folder.parent == cfg_module.PROMPT_SKILLS_DIR.resolve():
                import shutil
                shutil.rmtree(folder, ignore_errors=True)
        elif kind == "mcp":
            servers = self.app.cfg.get("mcp_servers", [])
            if not any(x.get("name") == name for x in servers):
                return {"ok": False, "error": "MCP-сервер не найден"}
            self.app.cfg["mcp_servers"] = [x for x in servers if x.get("name") != name]
            try:
                extensions.disconnect_mcp_server(name)
            except Exception:
                logger.exception("Ошибка отключения MCP %s", name)
        else:
            return {"ok": False, "error": "Неизвестный тип расширения"}
        cfg_module.save(self.app.cfg)
        self.app._js("window.refreshSettings && window.refreshSettings()")
        return {"ok": True}


# ─── Главный класс приложения ─────────────────────────────────────────────────

class ContextAIApp:
    def __init__(self, cfg: dict, debug: bool = False, initial_paths: list[str] | None = None):
        self.cfg = cfg
        self.debug = debug
        self.window: Optional[webview.Window] = None
        self.tray = None
        self.hotkey_thread: Optional[HotkeyThread] = None
        self.current_agent: Optional[agent_module.Agent] = None
        self.pinned = False
        self.needs_setup = False
        self.hotkey_registered = False
        self.hotkey_error: Optional[str] = None
        self.pending_paths: list[str] = list(initial_paths or [])
        self.context_chips: dict[str, Any] = {}  # id -> ContextInfo
        self.source_hwnd = 0  # HWND окна, из которого вызвали утилиту
        self._js_queue: queue.Queue = queue.Queue()
        self.ui_ready = threading.Event()   # JS загрузился и запросил состояние
        self.pending_run: Optional[str] = None
        self.startup_notice: Optional[str] = None
        self.last_save_dir: Optional[str] = None  # куда «Сохранить» кладёт ответ
        self._last_warmup = 0.0
        self._confirm_lock = threading.Lock()
        self._confirm_seq = 0
        self._pending_confirm: Optional[dict] = None
        self._window_position = (self._center_x() - 340, self._center_y_top() - IDLE_WINDOW_HEIGHT // 2)

    def apply_hardware_mode(self, mode: str) -> None:
        """Применить авто/eco/max или оставить параметры под ручным контролем."""
        if mode not in {"auto", "eco", "max", "manual"}:
            raise ValueError("Неизвестный режим железа")
        self.cfg["hardware_mode"] = mode
        self.cfg["auto_hardware"] = mode != "manual"
        if mode == "manual":
            return
        hw = hw_module.detect()
        profile = hw_module.choose_profile(hw).to_dict()
        if mode == "eco":
            profile["num_ctx"] = min(int(profile.get("num_ctx", 4096)), 4096)
            profile["keep_alive"] = "2m" if hw.on_battery else "5m"
        elif mode == "max":
            profile["num_ctx"] = min(int(profile.get("num_ctx", 4096)), 4096) if hw.on_battery else 32768
            profile["keep_alive"] = "2m" if hw.on_battery else "60m"
        self.cfg["profile"] = profile
        self.cfg["num_ctx"] = int(profile.get("num_ctx", self.cfg.get("num_ctx", 8192)))
        self.cfg["keep_alive"] = profile.get("keep_alive", self.cfg.get("keep_alive", "10m"))
        self.cfg["hardware"] = {"fingerprint": hw_module.fingerprint(hw)}

    # ── Окно ─────────────────────────────────────────────────────────────────
    def create_window(self) -> None:
        ui_dir = getattr(cfg_module, "STATIC_DIR", cfg_module.APP_DIR) / "ui"
        if not ui_dir.exists():
            ui_dir = cfg_module.APP_DIR / "ui"
        url = str(ui_dir / "index.html")
        self.window = webview.create_window(
            title="ContextAI",
            url=url,
            width=IDLE_WINDOW_WIDTH,
            height=IDLE_WINDOW_HEIGHT,
            x=self._window_position[0],
            y=self._window_position[1],
            resizable=True,
            frameless=True,
            # The UI header moves the window with screen-coordinate deltas.
            easy_drag=False,
            on_top=True,
            background_color=WINDOW_BACKGROUND_COLOR,
            js_api=JSBridge(self),
            hidden=True,
            min_size=(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
        )
        self.window.events.closed += self._on_window_closed

    def _on_window_closed(self) -> None:
        # Пользовательское закрытие окна завершает приложение, чтобы пункт
        # в трее не оставался с уже уничтоженным WebView.
        if not getattr(self, "_quitting", False):
            self._quitting = True
            try:
                import extensions
                extensions.shutdown_extensions()
            except Exception:
                logger.exception("Ошибка закрытия расширений после закрытия окна")
            om.stop_server()
            if self.tray:
                self.tray.stop()
            if self.hotkey_thread:
                self.hotkey_thread.stop()

    def show_window(self) -> None:
        if self.window:
            self.window.show()
            self._js("document.getElementById('prompt-input')?.focus()")
        self.warmup_model()

    def warmup_model(self) -> None:
        """Начать загрузку модели, пока пользователь смотрит на окно (не чаще раза в 30 с)."""
        if self.current_agent is not None or self.needs_setup or time.monotonic() - self._last_warmup < 30:
            return
        self._last_warmup = time.monotonic()
        threading.Thread(target=agent_module.Agent(self.cfg).warmup, daemon=True, name="warmup").start()

    def handle_launch_request(self, paths: list[str], run: Optional[str] = None) -> None:
        """Запрос из меню Проводника/второго экземпляра: показать окно, добавить пути, выполнить действие."""
        paths = list(paths or [])
        if self.needs_setup:
            for p in paths:
                if p not in self.pending_paths:
                    self.pending_paths.append(p)
            self.pending_run = run or self.pending_run
            self.show_window()
            return
        chip = self.show_with_paths(paths) if paths else None
        if not paths:
            self.show_window()
        if not run or run == "ask":
            return
        cmd = next((c for c in self.cfg.get("quick_commands", []) if c.get("id") == run), None)
        if not cmd:
            self._toast(f"Действие «{run}» не найдено в быстрых командах.")
            return
        if chip is None and paths:
            return  # пути не найдены — тост уже показан
        chips = [(chip["id"], self.context_chips[chip["id"]])] if chip else []
        result = self.run_quick_command(cmd, chips)
        if not result.get("ok"):
            self._toast(result.get("error", "Не удалось выполнить действие."))

    def run_quick_command(self, cmd: dict, chips: list[tuple[str, Any]]) -> dict:
        """Подставить контекст в шаблон быстрой команды и запустить генерацию."""
        prompt = str(cmd.get("prompt", ""))
        ctx_text = ""
        selection_text = ""
        file_paths: list[str] = []
        context_payloads: list[dict[str, Any]] = []
        for chip_id, chip in chips:
            info = context_module.ContextInfo(**chip) if isinstance(chip, dict) else chip
            ctx_text += context_module.context_to_prompt_block(info, context_budget_chars(self.cfg))
            context_payloads.append({
                "id": chip_id, "type": info.type, "summary": info.summary, "items": info.items,
                "truncated": info.truncated, "screenshot_b64": info.screenshot_b64,
                "window_title": info.window_title, "process_name": info.process_name,
            })
            if info.type == "text":
                selection_text += "\n".join(str(item.get("content", "")) for item in info.items or [])
            if info.type == "files":
                file_paths.extend(str(item) for item in (info.items or []) if isinstance(item, (str, Path)))

        if "{files_content}" in prompt:
            if not file_paths:
                return {"ok": False, "error": f"Для «{cmd.get('name', 'команды')}» выберите файлы или папку."}
            block, count = context_module.build_annotation_block(file_paths)
            if not count:
                return {"ok": False, "error": "В выбранном нет файлов для аннотации."}
            prompt = prompt.replace("{files_content}", block)
            # Содержимое уже в запросе — список имён из чипа не дублируем.
            context_payloads = []
        prompt = prompt.replace("{context}", ctx_text)
        prompt = prompt.replace("{selection}", selection_text or ctx_text)
        prompt = prompt.replace("{files}", "\n".join(file_paths)).strip()
        if not prompt:
            return {"ok": False, "error": f"У команды «{cmd.get('name', 'Без названия')}» не задан текст запроса."}

        self.last_save_dir = None
        if cmd.get("saveable") and file_paths:
            first = Path(file_paths[0])
            self.last_save_dir = str(first if first.is_dir() else first.parent)
        self.send_message(
            prompt,
            context_payloads,
            deep_thinking=bool(cmd.get("deep_thinking", False)),
            disable_tools=cmd.get("tools") is False,
            display_text=cmd.get("name"),
            saveable=bool(self.last_save_dir),
        )
        return {"ok": True}

    def save_response(self, text: str) -> dict:
        target_dir = self.last_save_dir
        if not target_dir or not str(text or "").strip():
            return {"ok": False, "error": "Нечего сохранять."}
        folder = Path(target_dir)
        if not folder.is_dir():
            return {"ok": False, "error": f"Папка недоступна: {folder}"}
        # Никогда не перезаписываем: «Аннотации.md», «Аннотации (2).md», …
        candidate = folder / "Аннотации.md"
        index = 2
        while candidate.exists():
            candidate = folder / f"Аннотации ({index}).md"
            index += 1
        try:
            with candidate.open("x", encoding="utf-8", newline="\n") as f:
                f.write(str(text).rstrip() + "\n")
        except OSError as exc:
            return {"ok": False, "error": f"Не удалось сохранить: {exc}"}
        return {"ok": True, "path": str(candidate), "name": candidate.name}

    def resize_window(self, width: int, height: int) -> None:
        """Resize while keeping the frameless window inside the primary screen."""
        if not self.window:
            return
        try:
            user32 = ctypes.windll.user32
            try:
                scale = user32.GetDpiForSystem() / 96
            except Exception:
                scale = 1
            # Рабочая область без панели задач (SPI_GETWORKAREA), в логических пикселях.
            work = ctypes.wintypes.RECT()
            if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0):
                work.left, work.top = 0, 0
                work.right, work.bottom = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
            area_top, area_bottom = round(work.top / scale), round(work.bottom / scale)
            max_width = max(MIN_WINDOW_WIDTH, round((work.right - work.left) / scale))
            max_height = max(MIN_WINDOW_HEIGHT, area_bottom - area_top)
            if not width:
                # Подгонка только по высоте: ширину берём у самого окна, а не из
                # window.innerWidth WebView (он может отличаться от размера окна).
                width = self.window.width or IDLE_WINDOW_WIDTH
            safe_width = max(MIN_WINDOW_WIDTH, min(int(width), max_width))
            safe_height = max(MIN_WINDOW_HEIGHT, min(int(height), max_height))
            self.window.resize(safe_width, safe_height)
            # Окно растёт вниз под ответ — не даём ему уйти за панель задач.
            x, y = self.get_window_position().values()
            if y + safe_height > area_bottom:
                self.move_window(x, max(area_top, area_bottom - safe_height))
        except (TypeError, ValueError, OSError) as exc:
            logger.warning("Не удалось изменить размер окна: %s", exc)

    def get_window_position(self) -> dict[str, int]:
        """Return the top-left corner in the logical pixel units used by pywebview."""
        if not self.window:
            return {"x": self._window_position[0], "y": self._window_position[1]}
        try:
            hwnd = self.window.native.Handle.ToInt32()
            rect = ctypes.wintypes.RECT()
            user32 = ctypes.windll.user32
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                raise OSError("GetWindowRect завершился с ошибкой")
            try:
                scale = user32.GetDpiForWindow(hwnd) / 96
            except Exception:
                scale = 1
            position = (round(rect.left / scale), round(rect.top / scale))
            self._window_position = position
        except Exception as exc:
            logger.debug("Не удалось прочитать позицию окна: %s", exc)
        return {"x": self._window_position[0], "y": self._window_position[1]}

    def move_window(self, x: int, y: int) -> None:
        """Move to an absolute logical position (matching the pointer coordinates)."""
        if not self.window:
            return
        try:
            self._window_position = (int(x), int(y))
            self.window.move(*self._window_position)
        except (TypeError, ValueError, OSError) as exc:
            logger.warning("Не удалось переместить окно: %s", exc)

    def show_with_paths(self, paths: list[str]) -> Optional[dict]:
        """Показать окно с добавлением переданных файлов/папок в чипы контекста."""
        if not paths:
            self.show_window()
            return None

        if self.needs_setup:
            # Сохраняем пути, пока идёт начальная настройка (не теряем их)
            for p in paths:
                if p not in self.pending_paths:
                    self.pending_paths.append(p)
            self.show_window()
            return None

        self.show_window()

        valid_paths: list[str] = []
        invalid_paths: list[str] = []
        for p in paths:
            try:
                p_obj = Path(p).resolve()
                if p_obj.exists():
                    valid_paths.append(str(p_obj))
                else:
                    invalid_paths.append(p)
            except Exception:
                invalid_paths.append(p)

        if invalid_paths:
            logger.warning("Переданные пути не существуют или недоступны: %s", invalid_paths)
            inv_str = ", ".join(Path(x).name for x in invalid_paths[:2])
            safe_msg = json.dumps(f"Путь не найден: {inv_str}", ensure_ascii=False)
            self._js(f"window.showToast && window.showToast({safe_msg})")

        if not valid_paths:
            return None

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

        self._js(f"window.onContext && window.onContext({js_ctx})")
        return ctx_dict

    def flush_pending_paths(self) -> None:
        """Переносит отложенные пути в контекст и передает в UI."""
        if not self.pending_paths and not self.pending_run:
            return
        self.needs_setup = False
        to_send, run = list(self.pending_paths), self.pending_run
        self.pending_paths.clear()
        self.pending_run = None
        self.handle_launch_request(to_send, run)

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

    def _toast(self, message: str) -> None:
        self._js(f"window.showToast && window.showToast({json.dumps(str(message), ensure_ascii=False)})")

    def choose_file(self, file_types: tuple[str, ...]) -> Optional[str]:
        """Открыть системный диалог выбора файла из API-моста."""
        if not self.window:
            return None
        try:
            selected = self.window.create_file_dialog(webview.FileDialog.OPEN, file_types=file_types)
            if isinstance(selected, (list, tuple)):
                return str(selected[0]) if selected else None
            return str(selected) if selected else None
        except Exception:
            logger.exception("Не удалось открыть диалог выбора файла")
            return None

    def set_autostart(self, enabled: bool) -> None:
        """Создать или удалить запись запуска текущей версии приложения."""
        run_key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_key_path) as key:
            value_name = "ContextAI"
            if enabled:
                command = autostart_command()
                try:
                    current, _ = winreg.QueryValueEx(key, value_name)
                except OSError:
                    current = None
                if current != command:
                    winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, command)
            else:
                try:
                    winreg.DeleteValue(key, value_name)
                except FileNotFoundError:
                    pass

    # ── Хоткей ───────────────────────────────────────────────────────────────
    def on_hotkey(self) -> None:
        """Обработчик нажатия основного хоткея."""
        # Прогрев модели параллельно с захватом контекста
        self.warmup_model()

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
    def send_message(self, text: str, context_chips: list, deep_thinking: bool | None = None,
                     disable_tools: bool = False, display_text: str | None = None,
                     saveable: bool = False) -> None:
        """Запускаем агентный цикл в отдельном потоке."""
        if not text.strip():
            return

        # Подготавливаем messages для Ollama
        messages = self._build_messages(text, context_chips)

        start_info = json.dumps({"title": display_text, "saveable": bool(saveable)}, ensure_ascii=False)
        self._js(f"window.onGenerationStart && window.onGenerationStart({start_info})")

        active_context_paths: list[str] = []
        for chip in (context_chips or []):
            if isinstance(chip, dict):
                c_items = chip.get("items", [])
            elif hasattr(chip, "items"):
                c_items = getattr(chip, "items", [])
            else:
                c_items = []
            for item in c_items:
                if isinstance(item, str):
                    active_context_paths.append(item)
                elif isinstance(item, dict) and "path" in item:
                    active_context_paths.append(str(item["path"]))
        for c in self.context_chips.values():
            for item in getattr(c, "items", []):
                if isinstance(item, str) and item not in active_context_paths:
                    active_context_paths.append(item)

        requested = messages[-1].get("contextai_action") if messages else None
        if isinstance(requested, dict) and requested.get("path") and requested["path"] not in active_context_paths:
            active_context_paths.append(requested["path"])  # папка, названная пользователем

        agent_cfg = dict(self.cfg)
        agent_cfg["active_context_paths"] = active_context_paths
        if deep_thinking is not None:
            agent_cfg["deep_thinking"] = bool(deep_thinking)
        if disable_tools:
            agent_cfg["disable_tools"] = True
        agent = agent_module.Agent(agent_cfg)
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

        # «Выполнить все»: разрешение на создание папок/файлов до конца этого
        # запроса. Только для создания — оно ничего не перезаписывает и не удаляет.
        approve_all_creation = {"active": False}

        def confirm_cb(msg: str, allow_all: bool = False) -> bool:
            """Синхронно спрашиваем пользователя через UI и ждём ответа."""
            if allow_all and approve_all_creation["active"]:
                return True
            answer = self._ask_confirm(msg, agent, allow_all=allow_all)
            if answer == "all":
                approve_all_creation["active"] = True
                return True
            return bool(answer)

        def on_tool_call(name: str, args: dict) -> dict:
            if name.startswith(("skill_", "mcp_")):
                import extensions
                # Инструменты расширений могут делать что угодно (писать файлы,
                # ходить в сеть), поэтому каждый вызов подтверждает пользователь.
                args_preview = json.dumps(args, ensure_ascii=False, indent=1)
                if len(args_preview) > 800:
                    args_preview = args_preview[:800] + "…"
                if not confirm_cb(f"Модель хочет вызвать инструмент расширения «{name}».\n"
                                  f"Аргументы:\n{args_preview}\n\nРазрешить?"):
                    return {"ok": False, "data": "Действие отменено пользователем."}
                return extensions.execute_extension_tool(name, args)

            fn_info = tools_module._REGISTRY.get(name)
            needs_confirm = bool(fn_info and (fn_info[1] or fn_info[2]))
            tool_cfg, tool_confirm = agent_cfg, confirm_cb
            if name in CREATION_TOOLS:
                def tool_confirm(msg: str) -> bool:
                    return confirm_cb(msg, allow_all=True)
            # Явная просьба пользователя (распознана из его текста, а не придумана
            # моделью) выполняется и при выключенном изменении файлов — но только
            # после подтверждения со списком всех перемещений.
            if (name == "sort_files_by_type" and getattr(agent, "user_action_in_progress", False)
                    and not agent_cfg.get("tools_modify_enabled", False)):
                tool_cfg = dict(agent_cfg, tools_modify_enabled=True)

                def tool_confirm(msg: str) -> bool:
                    return confirm_cb(
                        "Изменение файлов выключено в настройках — разрешить только эту операцию?\n\n" + msg
                    )
            result = tools_module.execute_tool(name, args, tool_cfg, tool_confirm if needs_confirm else None)
            if name == "install_extension_from_library" and result.get("ok"):
                self._js("window.refreshSettings && window.refreshSettings()")
            return result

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
            # Показываем уже сгенерированный текст, а не теряем хвост буфера.
            if token_buffer:
                txt = "".join(token_buffer)
                token_buffer.clear()
                self._js(f"window.onToken && window.onToken({json.dumps(txt, ensure_ascii=False)})")
            safe = json.dumps(msg, ensure_ascii=False)
            self._js(f"window.onGenerationError && window.onGenerationError({safe})")
            self.current_agent = None

        threading.Thread(
            target=agent.stream_chat,
            args=(messages, on_token, on_think, on_tool_call, on_done, on_error),
            daemon=True,
            name="agent-stream",
        ).start()

    def _ask_confirm(self, msg: str, agent: "agent_module.Agent", timeout: float = 120.0,
                     allow_all: bool = False) -> bool | str:
        """Показать диалог подтверждения и дождаться ответа, остановки агента или тайм-аута."""
        with self._confirm_lock:
            self._confirm_seq += 1
            confirm_id = self._confirm_seq
            pending = {"id": confirm_id, "result": False, "event": threading.Event()}
            self._pending_confirm = pending
        safe_msg = json.dumps(msg, ensure_ascii=False)
        try:
            self._js(
                f"window.showConfirm({safe_msg}, {{allowAll: {json.dumps(bool(allow_all))}}}).then("
                f"  r => window.pywebview.api.confirm_action(r, {confirm_id})"
                f")"
            )
        except Exception:
            logger.exception("Не удалось показать диалог подтверждения")
            return False
        deadline = time.monotonic() + timeout
        try:
            while not pending["event"].wait(timeout=0.25):
                if agent._stop():
                    logger.info("Подтверждение отменено: генерация остановлена")
                    self._js("window.cancelConfirm && window.cancelConfirm()")
                    return False
                if time.monotonic() > deadline:
                    logger.error("Истекло время ожидания подтверждения")
                    self._js("window.cancelConfirm && window.cancelConfirm()")
                    return False
            return pending["result"] if pending["result"] == "all" else bool(pending["result"])
        finally:
            with self._confirm_lock:
                if self._pending_confirm is pending:
                    self._pending_confirm = None

    def _confirm_result(self, result: bool | str, confirm_id: int | None = None) -> None:
        """Вызывается из JS когда пользователь нажал кнопку подтверждения."""
        with self._confirm_lock:
            pending = self._pending_confirm
            # Ответ на устаревший (отменённый) диалог не должен подтвердить новый.
            if not pending or (confirm_id is not None and pending["id"] != confirm_id):
                return
            pending["result"] = "all" if result == "all" else bool(result)
            pending["event"].set()

    def _build_messages(self, text: str, chips: list) -> list[dict]:
        """Строим нативное для Ollama сообщение, включая выбранные изображения."""
        ctx_blocks: list[str] = []
        image_payloads: list[str] = []
        image_names: list[str] = []
        image_errors: list[str] = []
        selected_folders: list[str] = []
        image_extensions = {".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
        max_side = self.cfg.get("image_max_side", 1280)
        context_budget = context_budget_chars(self.cfg)

        for chip in chips:
            if isinstance(chip, context_module.ContextInfo):
                chip = {
                    "type": chip.type, "summary": chip.summary, "items": chip.items,
                    "truncated": chip.truncated, "screenshot_b64": chip.screenshot_b64,
                    "window_title": chip.window_title, "process_name": chip.process_name,
                }
            if not isinstance(chip, dict) or chip.get("type") == "none":
                continue
            chip_type = chip.get("type", "none")
            items = chip.get("items", [])
            if chip_type == "files":
                regular_files = []
                for item in items:
                    path = str(item)
                    try:
                        if Path(path).is_dir():
                            selected_folders.append(str(Path(path).resolve()))
                    except OSError:
                        pass
                    if Path(path).suffix.lower() not in image_extensions:
                        regular_files.append(item)
                        continue
                    if len(image_payloads) >= 8:
                        image_errors.append(f"{Path(path).name}: можно приложить не более 8 изображений")
                        continue
                    try:
                        image_payloads.append(_encode_image_for_ollama(path, max_side))
                        image_names.append(Path(path).name)
                    except Exception as exc:
                        logger.warning("Не удалось подготовить изображение %s: %s", path, exc)
                        image_errors.append(f"{Path(path).name}: {exc}")
                if regular_files:
                    info = context_module.ContextInfo(type="files", summary=chip.get("summary", ""), items=regular_files)
                    block = context_module.context_to_prompt_block(info, context_budget)
                    if block:
                        ctx_blocks.append(block)
                continue

            info = context_module.ContextInfo(
                type=chip_type,
                summary=chip.get("summary", ""),
                items=items,
            )
            block = context_module.context_to_prompt_block(info, context_budget)
            if block:
                ctx_blocks.append(block)

            if chip_type == "screenshot":
                ctx_info = self.context_chips.get(chip.get("id"))
                screenshot_b64 = getattr(ctx_info, "screenshot_b64", None)
                if screenshot_b64:
                    image_payloads.append(screenshot_b64)
                    image_names.append("снимок экрана")

        content_parts = []
        if image_names:
            names = ", ".join(image_names)
            content_parts.append(
                f"Прикреплённые изображения ({names}) переданы модели как визуальные данные. "
                "Проанализируй само изображение; не ищи его в файловой системе и не читай как текст."
            )
        if image_errors:
            content_parts.append("Не удалось открыть некоторые изображения: " + "; ".join(image_errors))
        content_parts.extend(ctx_blocks)
        content_parts.append(text)

        import extension_library
        sys_prompt = extension_library.append_prompt_skills(
            self.cfg.get("system_prompt", cfg_module.DEFAULT_CONFIG["system_prompt"]), self.cfg
        )
        if image_payloads:
            sys_prompt += (
                " Если в сообщении приложены изображения, анализируй их визуально по вложенным данным; "
                "не используй файловые инструменты для поиска или чтения этих изображений."
            )
        if selected_folders:
            folder_list = "\n".join(selected_folders)
            sys_prompt += (
                f"\n\nПользователь явно выбрал для работы следующие папки:\n{folder_list}\n"
                "Чтение, перечисление и анализ содержимого этих папок и их файлов полностью разрешены. "
                "Дерево папки и начало содержимого файлов уже приложены в блоке контекста — отвечай по ним. "
                "Если нужного файла или подробностей там нет, вызови read_text_file или list_dir. "
                "Отвечай на вопросы о файлах и содержимом папки прямо и информативно. "
            )
            if self.cfg.get("tools_modify_enabled", False):
                sys_prompt += (
                    "Инструменты изменения файлов включены. "
                    "Создать папку — create_folder(path); несколько папок — одним вызовом "
                    "create_folders(paths=[...]); создать новый текстовый файл с содержимым — "
                    "write_text_file(path, content); пути указывай полные, внутри выбранной папки. "
                    "Разложить файлы по папкам — sort_files_by_type. "
                    "Не утверждай, что файл создан или перемещён, пока инструмент не вернёт успех."
                )
            else:
                sys_prompt += (
                    "Инструменты чтения работают в полном объёме. Однако операции модификации файлов (сортировка, "
                    "перемещение, удаление) сейчас выключены в настройках безопасности. "
                    "Если пользователь попросит изменить, переместить, удалить или рассортировать файлы, вежливо "
                    "объясни, что для изменения файлов требуется включить «Разрешить инструменты изменения файлов» "
                    "в разделе «Безопасность»."
                )

        user_message: dict[str, Any] = {
            "role": "user",
            "content": "\n\n".join(part for part in content_parts if part),
        }
        # Explicit folder-sorting requests should not depend on small local
        # models deciding to emit a native Ollama tool call.
        sort_request = detect_sort_request(text)
        if sort_request:
            # Папка из запроса («…разложи H:\\Work\\Папка…») важнее чипа контекста.
            target_folder = find_folder_in_text(text) or (selected_folders[0] if selected_folders else None)
            if target_folder:
                user_message["contextai_action"] = {
                    "name": "sort_files_by_type",
                    "path": target_folder,
                    "per_file": sort_request["per_file"],
                    "create_summary": sort_request["create_summary"],
                }
        if image_payloads:
            user_message["images"] = image_payloads
        return [
            {"role": "system", "content": sys_prompt},
            user_message,
        ]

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
        _last_js_time = 0.0

        def progress(state: om.SetupState):
            nonlocal _last_js_time
            now = time.monotonic()
            if not (state.done or state.error) and (now - _last_js_time < 0.12):
                return
            _last_js_time = now

            data = {
                "steps": state.steps,
                "done": state.done,
                "error": state.error,
            }
            safe = json.dumps(data, ensure_ascii=False)
            self._js(f"window.onSetupProgress && window.onSetupProgress({safe})")

        def done(cfg: dict):
            self.cfg.update(cfg)
            self.needs_setup = False
            logger.info("Установка завершена")
            self.flush_pending_paths()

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
        self._quitting = True
        try:
            import extensions
            extensions.shutdown_extensions()
        except Exception:
            logger.exception("Ошибка закрытия расширений")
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
    import extension_library
    messages = [{"role": "system", "content": extension_library.append_prompt_skills(cfg.get("system_prompt", ""), cfg)}]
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
        def confirm(message):
            answer = input(f"{message}\nРазрешить? [y/N]: ").strip().lower()
            return answer in ("y", "yes", "д", "да")

        def on_tool_call(name, arguments):
            if name.startswith(("skill_", "mcp_")):
                import extensions
                if not confirm(f"Вызвать инструмент расширения «{name}» с аргументами {json.dumps(arguments, ensure_ascii=False)[:800]}?"):
                    return {"ok": False, "data": "Действие отменено пользователем."}
                return extensions.execute_extension_tool(name, arguments)
            fn_info = tools_module._REGISTRY.get(name)
            needs_confirm = bool(fn_info and (fn_info[1] or fn_info[2]))
            return tools_module.execute_tool(name, arguments, cfg, confirm if needs_confirm else None)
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
    try:
        from context import init_dpi_awareness
        init_dpi_awareness()
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="ContextAI")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--hardware", action="store_true")
    parser.add_argument("--no-ui", action="store_true")
    parser.add_argument("--doctor", action="store_true", help="Диагностика окружения Python и зависимостей")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--run", default=None, help="Сразу выполнить действие (id быстрой команды) над путями")
    parser.add_argument("--tray", action="store_true", help="Запуск в трей без показа окна (автозапуск)")
    parser.add_argument("paths", nargs="*", help="Файлы или папки для контекста")
    args = parser.parse_args()

    if args.doctor:
        return env_check.run_doctor()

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
    if not ensure_single_instance(args.paths, args.run):
        logger.info("Уже запущен — сигнализируем первому экземпляру")
        return 0

    args.paths = [normalize_launch_path(p) for p in args.paths]
    app = ContextAIApp(cfg, debug=args.debug, initial_paths=args.paths)
    app.pending_run = args.run
    if cfg.get("autostart"):
        try:
            app.set_autostart(True)  # обновит путь, если программа переехала
        except Exception:
            logger.exception("Не удалось обновить запись автозапуска")

    # Проверяем нужен ли setup
    port = cfg.get("ollama_port", 11434)
    ver = om._query_server_version(port)
    has_server = ver and om.version_ok(ver)
    has_model = om.model_exists(cfg.get("model", "qwen3-vl:2b"), port) if has_server else False
    app.needs_setup = not (has_server and has_model)

    # Глобальные хоткеи по умолчанию выключены: ContextAI вызывается из меню
    # Проводника и из трея. Включаются ключом hotkeys_enabled в config.json.
    hotkeys_enabled = bool(cfg.get("hotkeys_enabled", False))
    if hotkeys_enabled:
        app.hotkey_thread = HotkeyThread(app)
        app.hotkey_thread.start()
        if not app.hotkey_thread.registration_ready.wait(timeout=5.0):
            app.hotkey_registered = False
            app.hotkey_error = "Обработчик горячей клавиши не ответил за 5 секунд."
            logger.error(app.hotkey_error)
    else:
        logger.info("Глобальные горячие клавиши отключены (вызов через меню ПКМ и трей)")

    setup_tray(app)

    # Фоновый наблюдатель флага второго экземпляра
    threading.Thread(target=_watch_show_flag, args=(app,), daemon=True).start()

    # Если хоткей не удалось зарегистрировать, показываем окно и уведомляем пользователя.
    # При автозапуске (--tray) окно не навязываем: сообщение покажется при первом открытии.
    if not hotkeys_enabled:
        pass
    elif not app.hotkey_registered and args.tray:
        app.startup_notice = app.hotkey_error
    elif not app.hotkey_registered:
        def _notify_hotkey_failed():
            time.sleep(0.6)
            app.show_window()
            safe_err = json.dumps(
                f"{app.hotkey_error or 'Не удалось зарегистрировать горячую клавишу.'} "
                "Окно открыто; используйте иконку ContextAI в системном трее.",
                ensure_ascii=False,
            )
            app._js(f"window.showToast && window.showToast({safe_err})")
        threading.Thread(target=_notify_hotkey_failed, daemon=True).start()

    # Создаём и запускаем окно
    app.create_window()

    # Загружаем только скилы с совпадающим подтверждённым хешем; MCP
    # запускаются отдельно, чтобы медленный сервер не задерживал показ окна.
    def _load_extensions():
        try:
            import extensions
            extensions.load_configured_extensions(cfg, cfg_module.SKILLS_DIR)
        except Exception:
            logger.exception("Ошибка восстановления расширений")
    threading.Thread(target=_load_extensions, daemon=True, name="load-extensions").start()

    if app.needs_setup:
        # Запускаем установку после инициализации UI
        def _delayed_setup():
            time.sleep(0.5)  # Ждём готовности webview
            app.show_window()
            app.run_setup()
        threading.Thread(target=_delayed_setup, daemon=True).start()

    # Запускаем тихий фоновый check при повторных запусках
    if not app.needs_setup:
        def _bg_check():
            # Проверяем модель в фоне
            if not has_model:
                app.run_setup()
        threading.Thread(target=_bg_check, daemon=True).start()

        if args.paths or args.run:
            def _delayed_paths():
                app.ui_ready.wait(timeout=10)
                app.handle_launch_request(app.pending_paths, app.pending_run)
                app.pending_paths, app.pending_run = [], None
            threading.Thread(target=_delayed_paths, daemon=True).start()

    # Запуск pywebview (блокирующий вызов)
    try:
        webview.start(debug=args.debug)
    except Exception as exc:
        err_msg = f"Критическая ошибка запуска интерфейса (pywebview/WebView2): {exc}"
        logger.critical(err_msg, exc_info=True)
        env_check.log_startup_error(cfg_module.LOG_DIR, err_msg)
        env_check.show_fatal_error_dialog("Ошибка запуска ContextAI", err_msg)
        return 1

    # Cleanup
    om.stop_server()
    logger.info("ContextAI завершён")
    return 0


if __name__ == "__main__":
    sys.exit(main())
