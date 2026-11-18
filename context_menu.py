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
_ICON_CANDIDATES = [APP_DIR / "ui" / "icon.ico"]
if getattr(sys, "frozen", False):
    # В сборке PyInstaller __file__ лежит в _internal, а ui\ — рядом с exe.
    _ICON_CANDIDATES.insert(0, Path(sys.executable).resolve().parent / "ui" / "icon.ico")
ICON_PATH = next((p for p in _ICON_CANDIDATES if p.exists()), _ICON_CANDIDATES[-1])
APP_PY = APP_DIR / "app.py"

MENU_LABEL = "ContextAI"
ASK_ACTION = {"id": "ask", "name": "Открыть в ContextAI…"}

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
    run: str | None = None,
) -> str:
    """
    Формирует строку команды с надежным экранированием путей, содержащих пробелы и Unicode.

    По умолчанию меню указывает на ту копию приложения, из которой его ставят:
    собранный exe регистрирует сам себя (без app.py — его внутри сборки нет),
    запуск из исходников регистрирует pythonw + app.py. Старая сборка в dist\\
    сама по себе не используется: она может отставать от исходников.
    """
    run_part = f'--run {run} ' if run else ""
    if exe_path:
        resolved_exe = Path(exe_path).resolve()
        if resolved_exe.exists():
            return f'"{resolved_exe}" {run_part}"{param}"'
    elif py_bin is None and app_py is None and getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" {run_part}"{param}"'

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

    return f'"{resolved_py}" "{resolved_app}" {run_part}"{param}"'


def _fast_icon_path(winreg_mod: Any = None) -> str:
    """
    Иконка для меню с системного диска. Проводник читает её при каждом
    открытии меню; если проект лежит на HDD, это будит диск и меню
    появляется с задержкой в секунды.
    """
    if not ICON_PATH.exists():
        return ""
    if winreg_mod is not None:
        return str(ICON_PATH)  # тесты на моках: файлов не трогаем
    import os
    import shutil
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return str(ICON_PATH)
    target = Path(base) / "ContextAI" / "icon.ico"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.stat().st_size != ICON_PATH.stat().st_size:
            shutil.copy2(ICON_PATH, target)
        return str(target)
    except OSError:
        return str(ICON_PATH)


def notify_shell_changed(winreg_mod: Any = None) -> None:
    """
    Сообщить Проводнику, что регистрация команд изменилась (SHCNE_ASSOCCHANGED).
    Без этого Explorer может до перезапуска показывать закэшированный старый пункт.
    """
    if winreg_mod is not None or sys.platform != "win32":
        return  # тесты на моках реестра и не-Windows
    try:
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:
        pass


def _get_winreg(winreg_mod: Any = None) -> Any:
    if winreg_mod is not None:
        return winreg_mod
    import winreg
    return winreg


def menu_actions(quick_commands: list[dict] | None = None) -> list[dict]:
    """Пункты подменю: быстрые команды с menu=True, затем «Открыть в ContextAI…»."""
    if quick_commands is None:
        try:
            import config
            quick_commands = config.load().get("quick_commands", [])
        except Exception:
            quick_commands = []
    actions = []
    for cmd in quick_commands or []:
        cmd_id = str(cmd.get("id", ""))
        # id идёт в командную строку — только безопасные символы.
        if cmd.get("menu") and cmd_id and all(ch.isalnum() or ch in "-_" for ch in cmd_id):
            actions.append({"id": cmd_id, "name": str(cmd.get("name") or cmd_id)})
    actions.append(dict(ASK_ACTION))
    return actions


def _action_key(index: int, action_id: str) -> str:
    # Проводник сортирует подпункты по имени ключа — префикс задаёт порядок.
    return f"{index:02d}_{action_id}"


def _delete_tree(reg: Any, path: str) -> None:
    """Удалить ключ со всеми подключами (DeleteKey не умеет непустые ключи)."""
    enum_key = getattr(reg, "EnumKey", None)
    if enum_key is not None:
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, path) as key:
                children = []
                index = 0
                while True:
                    try:
                        children.append(enum_key(key, index))
                    except OSError:
                        break
                    index += 1
        except FileNotFoundError:
            return
        for child in children:
            _delete_tree(reg, f"{path}\\{child}")
    reg.DeleteKey(reg.HKEY_CURRENT_USER, path)


def install(
    winreg_mod: Any = None,
    py_bin: Path | str | None = None,
    app_py: Path | str | None = None,
    exe_path: Path | str | None = None,
    quick_commands: list[dict] | None = None,
) -> tuple[bool, list[str]]:
    """
    Устанавливает подменю «ContextAI ▸ действие» для всех типов в HKCU.
    Возвращает (ok, список успешных описаний).
    """
    reg = _get_winreg(winreg_mod)
    icon_str = _fast_icon_path(winreg_mod)
    actions = menu_actions(quick_commands)
    installed_targets: list[str] = []
    errors: list[str] = []

    for key_path, param, desc in TARGETS:
        try:
            # Старый формат (один пункт с command) и прежние подпункты убираем целиком.
            try:
                _delete_tree(reg, key_path)
            except FileNotFoundError:
                pass
            with reg.CreateKey(reg.HKEY_CURRENT_USER, key_path) as key:
                reg.SetValueEx(key, "MUIVerb", 0, reg.REG_SZ, MENU_LABEL)
                reg.SetValueEx(key, "SubCommands", 0, reg.REG_SZ, "")
                if icon_str:
                    reg.SetValueEx(key, "Icon", 0, reg.REG_SZ, icon_str)
            for index, action in enumerate(actions, 1):
                action_path = f"{key_path}\\shell\\{_action_key(index, action['id'])}"
                with reg.CreateKey(reg.HKEY_CURRENT_USER, action_path) as akey:
                    reg.SetValueEx(akey, "MUIVerb", 0, reg.REG_SZ, action["name"])
                run = None if action["id"] == "ask" else action["id"]
                cmd_str = get_command_string(param, py_bin=py_bin, app_py=app_py, exe_path=exe_path, run=run)
                with reg.CreateKey(reg.HKEY_CURRENT_USER, f"{action_path}\\command") as cmd_key:
                    reg.SetValueEx(cmd_key, "", 0, reg.REG_SZ, cmd_str)
            installed_targets.append(desc)
        except Exception as exc:
            errors.append(f"{desc}: {exc}")

    notify_shell_changed(winreg_mod)
    success = (len(installed_targets) == len(TARGETS)) and (len(errors) == 0)
    if success:
        print("[УСПЕХ] Подменю «ContextAI» добавлено в контекстное меню (ПКМ)!")
        print(f"Зарегистрировано типов: {len(installed_targets)} из {len(TARGETS)}; "
              f"действий: {', '.join(a['name'] for a in actions)}.")
        for t in installed_targets:
            print(f"  ✓ {t}")
    else:
        print(f"[ОШИБКА] Установка завершена не полностью! Ошибки: {'; '.join(errors)}")

    return success, installed_targets


def uninstall(winreg_mod: Any = None, quick_commands: list[dict] | None = None) -> tuple[bool, list[str]]:
    """
    Удаляет пункт меню из всех веток.
    Возвращает (ok, список очищенных описаний).
    """
    reg = _get_winreg(winreg_mod)
    cleaned: list[str] = []
    errors: list[str] = []
    known_children = ["command"]
    for index, action in enumerate(menu_actions(quick_commands), 1):
        child = f"shell\\{_action_key(index, action['id'])}"
        known_children += [f"{child}\\command", child]
    known_children.append("shell")

    for key_path, _, desc in TARGETS:
        try:
            if getattr(reg, "EnumKey", None) is None:
                # Реестр без перечисления подключей (моки): удаляем известные подключи.
                for child in known_children:
                    try:
                        reg.DeleteKey(reg.HKEY_CURRENT_USER, f"{key_path}\\{child}")
                    except FileNotFoundError:
                        pass
            _delete_tree(reg, key_path)
            cleaned.append(desc)
        except FileNotFoundError:
            cleaned.append(desc)
        except Exception as exc:
            errors.append(f"{desc}: {exc}")

    notify_shell_changed(winreg_mod)
    success = (len(errors) == 0)
    if success:
        print("[УСПЕХ] Пункт «ContextAI» удалён из контекстного меню Проводника.")
    else:
        print(f"[ОШИБКА] Ошибки при удалении: {'; '.join(errors)}")

    return success, cleaned


def check_status(winreg_mod: Any = None, quick_commands: list[dict] | None = None) -> dict[str, Any]:
    """
    Проверяет статус регистрации всех 3 типов меню (подменю с действиями).
    """
    reg = _get_winreg(winreg_mod)
    actions = menu_actions(quick_commands)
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
            "commands": [],
            "error": None,
        }
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, key_path) as k:
                try:
                    lbl, _ = reg.QueryValueEx(k, "MUIVerb")
                except FileNotFoundError:
                    lbl, _ = reg.QueryValueEx(k, "")  # старый формат
                item["label"] = lbl
            for index, action in enumerate(actions, 1):
                path = f"{key_path}\\shell\\{_action_key(index, action['id'])}\\command"
                with reg.OpenKey(reg.HKEY_CURRENT_USER, path) as ck:
                    cmd, _ = reg.QueryValueEx(ck, "")
                item["commands"].append(f"{action['name']}: {cmd}")
            item["command"] = item["commands"][0] if item["commands"] else None
            if item["label"] == MENU_LABEL and len(item["commands"]) == len(actions):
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
            for command in t["commands"]:
                print(f"      {command}")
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
