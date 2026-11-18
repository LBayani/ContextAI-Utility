"""Пути, которые Проводник передаёт в командной строке."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def test_drive_root_quote_is_repaired():
    from app import normalize_launch_path
    # Проводник: "%V" для корня диска → "I:\" → argv отдаёт 'I:"'
    assert normalize_launch_path('I:"') == "I:\\"
    assert normalize_launch_path("I:") == "I:\\"
    assert normalize_launch_path("I:\\") == "I:\\"
    assert normalize_launch_path(r"H:\Work\Кресло") == r"H:\Work\Кресло"
    assert normalize_launch_path(r"C:\a b\file.txt") == r"C:\a b\file.txt"


def test_real_windows_argv_for_drive_root():
    """Проверяем на настоящем разборе командной строки, как её строит реестр."""
    from app import parse_launch_args
    probe = "import sys, json; print(json.dumps(sys.argv[1:]))"
    # Ровно как команда из реестра: ... --run ask "%V" с %V = I:\
    cmdline = f'"{sys.executable}" -c "{probe}" --run ask "I:\\"'
    out = subprocess.run(cmdline, capture_output=True, text=True, shell=False).stdout
    import json
    argv = json.loads(out)
    assert argv == ["--run", "ask", 'I:"']  # так Windows и ломает путь
    assert parse_launch_args(argv)["paths"] == ["I:\\"]


def test_system_entries_hidden_from_folder_context(tmp_path):
    import context
    (tmp_path / "$RECYCLE.BIN").mkdir()
    (tmp_path / "System Volume Information").mkdir()
    (tmp_path / "desktop.ini").write_text("x", encoding="utf-8")
    (tmp_path / "отчёт.txt").write_text("квартальный отчёт", encoding="utf-8")
    block = context.context_to_prompt_block(context.ContextInfo(type="files", items=[str(tmp_path)]))
    assert "отчёт.txt" in block and "квартальный отчёт" in block
    assert "System Volume Information" not in block and "desktop.ini" not in block
