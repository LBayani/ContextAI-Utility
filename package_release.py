"""Собирает zip для публикации: dist/ContextAI-v<версия>-win64.zip

    python package_release.py

Отличия от build.bat:
- в exe и DLL не попадают пути с компьютера сборки (а в них имя пользователя);
- Visual C++ Runtime встроен, отдельно его ставить не нужно;
- в архив входят только перечисленные ниже файлы, а не всё содержимое dist;
- если в архиве найдено имя пользователя или путь к проекту, выпуск отменяется.
"""
import getpass
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "target" / "package"
STAGE = TARGET / "stage" / "ContextAI"


def cargo():
    local = Path.home() / ".cargo" / "bin" / "cargo.exe"
    return str(local) if local.is_file() else "cargo"


def build():
    cargo_home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")
    rustup_home = Path(os.environ.get("RUSTUP_HOME") or Path.home() / ".rustup")
    flags = ["-Ctarget-feature=+crt-static"]
    # Если подходит несколько замен, действует последняя, поэтому от общих к частным.
    for path, name in ((Path.home(), "home"), (cargo_home, "cargo"), (rustup_home, "rustup"), (ROOT, "contextai")):
        flags.append(f"--remap-path-prefix={path}={name}")
    # В путях бывают пробелы, поэтому не RUSTFLAGS, а вариант с разделителем \x1f.
    env = {k: v for k, v in os.environ.items() if k != "RUSTFLAGS"}
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)
    for extra in ([], ["--lib", "--bins", "--manifest-path", str(ROOT / "shell_ext" / "Cargo.toml")]):
        command = [cargo(), "build", "--release", "--locked", "--target-dir", str(TARGET), *extra]
        subprocess.run(command, cwd=ROOT, env=env, check=True)
    return TARGET / "release"


def stage(built):
    shutil.rmtree(STAGE.parent, ignore_errors=True)
    kit = STAGE / "win11_menu"
    kit.mkdir(parents=True)
    shutil.copy2(built / "ContextAI.exe", STAGE)
    for name in ("contextai_shell.dll", "contextai_menu_host.exe"):
        shutil.copy2(built / name, kit)
    # Только файлы из git: случайное содержимое папок в выпуск не попадёт.
    listed = subprocess.run(["git", "ls-files", "-z", "ui", "skills", "win11_menu", "README.md", "README.en.md"],
                            cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    for name in filter(None, listed.split("\0")):
        target = STAGE / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)


def find_personal_data():
    """Имя пользователя, домашняя папка и путь к проекту в любом файле (UTF-8 и UTF-16)."""
    words = {getpass.getuser(), Path.home().name, str(ROOT), str(ROOT.parent)}
    email = subprocess.run(["git", "config", "--global", "user.email"], cwd=ROOT,
                           capture_output=True, text=True, encoding="utf-8").stdout.strip()
    words.add(email)
    words |= {w.replace("\\", "/") for w in words} | {w.replace("\\", "\\\\") for w in words}
    patterns = [re.compile(re.escape(w.encode(code)), re.I)
                for w in words if len(w) > 2 for code in ("utf-8", "utf-16-le")]
    problems = []
    for path in sorted(p for p in STAGE.rglob("*") if p.is_file()):
        data = path.read_bytes()
        hits = sum(len(p.findall(data)) for p in patterns)
        if hits:
            problems.append(f"{path.relative_to(STAGE)}: {hits}")
    return problems


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    version = re.search(r'^version = "([^"]+)"', (ROOT / "Cargo.toml").read_text(encoding="utf-8"), re.M)[1]
    stage(build())
    problems = find_personal_data()
    if problems:
        print("Выпуск отменён, в файлах есть личные данные:\n  " + "\n  ".join(problems))
        return 1

    archive = ROOT / "dist" / f"ContextAI-v{version}-win64.zip"
    archive.parent.mkdir(exist_ok=True)
    files = sorted(p for p in STAGE.rglob("*") if p.is_file())
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as output:
        for path in files:
            output.write(path, path.relative_to(STAGE.parent))
    print(f"Готово: {archive} ({archive.stat().st_size / 2**20:.1f} МБ, файлов: {len(files)})")
    print("SHA-256:", hashlib.sha256(archive.read_bytes()).hexdigest())
    return 0


if __name__ == "__main__":
    sys.exit(main())
