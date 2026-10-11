"""
context_menu.py — Управление пунктом контекстного меню Проводника Windows (ПКМ).
Устанавливает/удаляет пункт «Спросить ContextAI» в HKCU (права администратора не требуются).
"""
from __future__ import annotations

import argparse
import sys
import winreg
from pathlib import Path

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

APP_DIR = Path(__file__).resolve().parent
ICON_PATH = APP_DIR / "ui" / "icon.ico"
APP_PY = APP_DIR / "app.py"
EXE_PATH = APP_DIR / "dist" / "ContextAI" / "ContextAI.exe"

MENU_NAME = "ContextAI"
MENU_LABEL = "Спросить ContextAI"

TARGETS = [
    # (key_path, param)
    (r"Software\Classes\*\shell\ContextAI", "%1"),
    (r"Software\Classes\Directory\shell\ContextAI", "%1"),
    (r"Software\Classes\Directory\Background\shell\ContextAI", "%V"),
]


def _get_command(param: str) -> str:
    if EXE_PATH.exists():
        return f'"{EXE_PATH}" "{param}"'
    python_dir = Path(sys.executable).parent
    pythonw = python_dir / "pythonw.exe"
    py_bin = pythonw if pythonw.exists() else Path(sys.executable)
    return f'"{py_bin}" "{APP_PY}" "{param}"'


def install() -> bool:
    """Устанавливает пункт меню для файлов, папок и фона папок."""
    try:
        icon_str = str(ICON_PATH) if ICON_PATH.exists() else ""
        for key_path, param in TARGETS:
            cmd_str = _get_command(param)

            # Создаем основной ключ shell\ContextAI
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, MENU_LABEL)
                if icon_str:
                    winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon_str)

            # Создаем подключ command
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{key_path}\\command") as cmd_key:
                winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, cmd_str)

        print("[УСПЕХ] Пункт «Спросить ContextAI» успешно добавлен в контекстное меню (ПКМ)!")
        print("Теперь при клике правой кнопкой мыши по файлу или папке доступен пункт ContextAI.")
        return True
    except Exception as exc:
        print(f"[ОШИБКА] Не удалось установить контекстное меню: {exc}")
        return False


def uninstall() -> bool:
    """Удаляет пункт меню из всех веток."""
    success = True
    for key_path, _ in TARGETS:
        try:
            # Сначала удаляем command
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, f"{key_path}\\command")
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"Ошибка при удалении {key_path}\\command: {exc}")
            success = False

        try:
            # Затем удаляем ContextAI
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"Ошибка при удалении {key_path}: {exc}")
            success = False

    if success:
        print("[УСПЕХ] Пункт «Спросить ContextAI» успешно удалён из контекстного меню.")
    return success


def status() -> None:
    """Проверяет текущий статус установки меню."""
    installed = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, TARGETS[0][0]) as key:
            val, _ = winreg.QueryValueEx(key, "")
            installed = True
            print(f"[СТАТУС] Контекстное меню УСТАНОВЛЕНО (название: «{val}»)")
    except FileNotFoundError:
        print("[СТАТУС] Контекстное меню НЕ установлено.")
    except Exception as exc:
        print(f"[СТАТУС] Ошибка проверки: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="ContextAI context menu setup")
    parser.add_argument("--install", action="store_true", help="Установить меню ПКМ")
    parser.add_argument("--uninstall", action="store_true", help="Удалить меню ПКМ")
    parser.add_argument("--status", action="store_true", help="Проверить статус")
    args = parser.parse_args()

    if args.install:
        return 0 if install() else 1
    elif args.uninstall:
        return 0 if uninstall() else 1
    elif args.status:
        status()
        return 0
    else:
        # По умолчанию производим установку
        return 0 if install() else 1


if __name__ == "__main__":
    sys.exit(main())
