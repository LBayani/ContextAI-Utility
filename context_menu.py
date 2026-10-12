"""
context_menu.py — Управление пунктом контекстного меню Проводника Windows (ПКМ).
Устанавливает/удаляет пункт «Спросить ContextAI» в HKCU (права администратора не требуются).
Поддерживает:
  1. Файлы (*)
  2. Папки (Directory)
  3. Фон окна Проводника (Directory\\Background)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

APP_DIR = Path(__file__).resolve().parent
ICON_PATH = APP_DIR / "ui" / "icon.ico"
APP_PY = APP_DIR / "app.py"
EXE_PATH = APP_DIR / "dist" / "ContextAI" / "ContextAI.exe"

MENU_LABEL = "Спросить ContextAI"

TARGETS: list[tuple[str, str, str]] = [
    (r"Software\Classes\*\shell\ContextAI", "%1", "Файлы (*)"),
    (r"Software\Classes\Directory\shell\ContextAI", "%1", "Папки (Directory)"),
    (r"Software\Classes\Directory\Background\shell\ContextAI", "%V", "Фон окна Проводника (Directory\\Background)"),
]


def get_command_string(
    param: str,
    py_bin: Path | str | None = None,
    app_py: Path | str | None = None,
    exe_path: Path | str | None = None,
) -> str:
    """
    Формирует строку команды с надежным экранированием путей, содержащих пробелы и Unicode.
    """
    if exe_path:
        resolved_exe = Path(exe_path).resolve()
        if resolved_exe.exists():
            return f'"{resolved_exe}" "{param}"'
    elif py_bin is None and app_py is None and EXE_PATH.exists():
        return f'"{EXE_PATH.resolve()}" "{param}"'

    resolved_app = Path(app_py or APP_PY).resolve()

    if py_bin:
        resolved_py = Path(py_bin).resolve()
    else:
        python_dir = Path(sys.executable).parent
        pythonw = python_dir / "pythonw.exe"
        resolved_py = pythonw.resolve() if pythonw.exists() else Path(sys.executable).resolve()

    # Если передан python.exe, но рядом есть pythonw.exe — используем pythonw.exe для тихого запуска
    if resolved_py.name.lower() == "python.exe":
        sibling_pythonw = resolved_py.parent / "pythonw.exe"
        if sibling_pythonw.exists():
            resolved_py = sibling_pythonw.resolve()

    return f'"{resolved_py}" "{resolved_app}" "{param}"'


def _get_winreg(winreg_mod: Any = None) -> Any:
    if winreg_mod is not None:
        return winreg_mod
    import winreg
    return winreg


def install(
    winreg_mod: Any = None,
    py_bin: Path | str | None = None,
    app_py: Path | str | None = None,
    exe_path: Path | str | None = None,
) -> tuple[bool, list[str]]:
    """
    Устанавливает пункт меню для всех поддерживаемых типов в HKCU.
    Возвращает (ok, список успешных описаний).
    """
    reg = _get_winreg(winreg_mod)
    icon_str = str(ICON_PATH) if ICON_PATH.exists() else ""
    installed_targets: list[str] = []
    errors: list[str] = []

    for key_path, param, desc in TARGETS:
        cmd_str = get_command_string(param, py_bin=py_bin, app_py=app_py, exe_path=exe_path)
        try:
            # Создаем ключ shell\ContextAI
            with reg.CreateKey(reg.HKEY_CURRENT_USER, key_path) as key:
                reg.SetValueEx(key, "", 0, reg.REG_SZ, MENU_LABEL)
                if icon_str:
                    reg.SetValueEx(key, "Icon", 0, reg.REG_SZ, icon_str)

            # Создаем подключ command
            with reg.CreateKey(reg.HKEY_CURRENT_USER, f"{key_path}\\command") as cmd_key:
                reg.SetValueEx(cmd_key, "", 0, reg.REG_SZ, cmd_str)

            installed_targets.append(desc)
        except Exception as exc:
            errors.append(f"{desc}: {exc}")

    success = (len(installed_targets) == len(TARGETS)) and (len(errors) == 0)
    if success:
        print("[УСПЕХ] Пункт «Спросить ContextAI» успешно добавлен в контекстное меню (ПКМ)!")
        print(f"Зарегистрировано типов: {len(installed_targets)} из {len(TARGETS)}.")
        for t in installed_targets:
            print(f"  ✓ {t}")
    else:
        print(f"[ОШИБКА] Установка завершена не полностью! Ошибки: {'; '.join(errors)}")

    return success, installed_targets


def uninstall(winreg_mod: Any = None) -> tuple[bool, list[str]]:
    """
    Удаляет пункт меню из всех веток.
    Возвращает (ok, список очищенных описаний).
    """
    reg = _get_winreg(winreg_mod)
    cleaned: list[str] = []
    errors: list[str] = []

    for key_path, _, desc in TARGETS:
        target_failed = False
        try:
            reg.DeleteKey(reg.HKEY_CURRENT_USER, f"{key_path}\\command")
        except FileNotFoundError:
            pass
        except Exception as exc:
            errors.append(f"{desc} (command): {exc}")
            target_failed = True

        try:
            reg.DeleteKey(reg.HKEY_CURRENT_USER, key_path)
        except FileNotFoundError:
            pass
        except Exception as exc:
            errors.append(f"{desc}: {exc}")
            target_failed = True

        if not target_failed:
            cleaned.append(desc)

    success = (len(errors) == 0)
    if success:
        print("[УСПЕХ] Пункт «Спросить ContextAI» успешно удалён из контекстного меню Проводника.")
    else:
        print(f"[ОШИБКА] Ошибки при удалении: {'; '.join(errors)}")

    return success, cleaned


def check_status(winreg_mod: Any = None) -> dict[str, Any]:
    """
    Проверяет статус регистрации всех 3 типов меню.
    """
    reg = _get_winreg(winreg_mod)
    results = []
    installed_count = 0

    for key_path, param, desc in TARGETS:
        item: dict[str, Any] = {
            "name": desc,
            "key": key_path,
            "param": param,
            "installed": False,
            "label": None,
            "command": None,
            "error": None,
        }
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, key_path) as k:
                lbl, _ = reg.QueryValueEx(k, "")
                item["label"] = lbl

            with reg.OpenKey(reg.HKEY_CURRENT_USER, f"{key_path}\\command") as ck:
                cmd, _ = reg.QueryValueEx(ck, "")
                item["command"] = cmd

            if item["label"] and item["command"]:
                item["installed"] = True
                installed_count += 1
        except FileNotFoundError:
            item["installed"] = False
        except Exception as exc:
            item["installed"] = False
            item["error"] = str(exc)

        results.append(item)

    all_installed = (installed_count == len(TARGETS))
    return {
        "all_installed": all_installed,
        "installed_count": installed_count,
        "total_count": len(TARGETS),
        "targets": results,
    }


def status(winreg_mod: Any = None) -> int:
    """Выводит подробный статус в консоль и возвращает 0 если всё установлено, иначе 1."""
    stat = check_status(winreg_mod)
    print("======================================================")
    print("    Статус контекстного меню ContextAI (ПКМ)         ")
    print("======================================================")
    for t in stat["targets"]:
        status_label = "[OK] УСТАНОВЛЕНО" if t["installed"] else "[--] НЕ УСТАНОВЛЕНО"
        print(f"{status_label:20} : {t['name']}")
        if t["installed"]:
            print(f"      Название:  «{t['label']}»")
            print(f"      Команда:   {t['command']}")
        elif t["error"]:
            print(f"      Ошибка:    {t['error']}")

    print("------------------------------------------------------")
    if stat["all_installed"]:
        print(f"[ИТОГ] Контекстное меню установлено полностью ({stat['installed_count']}/{stat['total_count']}).")
        return 0
    elif stat["installed_count"] > 0:
        print(f"[ИТОГ] Контекстное меню установлено частично ({stat['installed_count']}/{stat['total_count']}).")
        print("       Запустите install_context_menu.bat для полной регистрации.")
        return 1
    else:
        print(f"[ИТОГ] Контекстное меню не установлено (0/{stat['total_count']}).")
        print("       Для установки запустите install_context_menu.bat.")
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="ContextAI context menu setup")
    parser.add_argument("--install", action="store_true", help="Установить меню ПКМ")
    parser.add_argument("--uninstall", action="store_true", help="Удалить меню ПКМ")
    parser.add_argument("--status", action="store_true", help="Проверить статус")
    args = parser.parse_args()

    if args.install:
        ok, _ = install()
        return 0 if ok else 1
    elif args.uninstall:
        ok, _ = uninstall()
        return 0 if ok else 1
    elif args.status:
        return status()
    else:
        return status()


if __name__ == "__main__":
    sys.exit(main())
