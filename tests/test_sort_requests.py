"""Явные просьбы разложить файлы по папкам."""
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

USER_PHRASE = ("раскидать файлы в этой папке {path} по своим папкам и назвать "
               "каждую папку именем файла который внутри")


@pytest.mark.parametrize("text, per_file", [
    ("раскидай файлы по своим папкам и назови каждую папку именем файла", True),
    ("Разложи файлы по папкам по типам", False),
    ("отсортируй файлы", False),
    ("распредели файлы, каждый файл в отдельную папку", True),
    ("Разнеси всё по папкам", False),
    ("sort files per file", True),
])
def test_sort_phrases_are_recognized(text, per_file):
    from app import detect_sort_request
    result = detect_sort_request(text)
    assert result is not None and result["per_file"] is per_file


@pytest.mark.parametrize("text", [
    "что в папке?",
    "организуй мне встречу в пятницу",
    "кратко опиши файлы",
])
def test_other_requests_are_not_sorting(text):
    from app import detect_sort_request
    assert detect_sort_request(text) is None


def test_folder_path_with_spaces_is_found_in_text(tmp_path):
    from app import find_folder_in_text
    folder = tmp_path / "Ai" / "Новая папка"
    folder.mkdir(parents=True)
    text = USER_PHRASE.format(path=folder)
    assert find_folder_in_text(text) == str(folder.resolve())
    assert find_folder_in_text("никаких путей тут нет") is None


def _make_app(cfg):
    from app import ContextAIApp
    app = ContextAIApp.__new__(ContextAIApp)
    app.cfg = cfg
    app.context_chips = {}
    app.current_agent = None
    app.js_calls = []
    app._js = app.js_calls.append
    app._save_history = lambda *a, **k: None
    app.confirm_messages = []

    def fake_confirm(msg, agent, timeout=120.0, allow_all=False):
        app.confirm_messages.append(msg)
        return True  # пользователь нажал «Выполнить»
    app._ask_confirm = fake_confirm
    return app


def _run_and_wait(app, text, chips):
    threads_before = set(threading.enumerate())
    app.send_message(text, chips)
    for t in set(threading.enumerate()) - threads_before:
        if t.name == "agent-stream":
            t.join(10)


def test_user_request_moves_files_even_with_modify_disabled(tmp_path, monkeypatch):
    import agent as agent_module
    folder = tmp_path / "Новая папка"
    folder.mkdir()
    for name in ("41_Medium.mp4", "43_Medium.mp4"):
        (folder / name).write_bytes(b"\x00")
    # Модель не нужна: явный запрос выполняется до обращения к ней.
    monkeypatch.setattr(agent_module.httpx, "Client", lambda *a, **k: pytest.fail("модель не должна вызываться"))

    app = _make_app({"tools_modify_enabled": False, "whitelist_roots": []})
    _run_and_wait(app, USER_PHRASE.format(path=folder), [])

    assert (folder / "41_Medium" / "41_Medium.mp4").exists()
    assert (folder / "43_Medium" / "43_Medium.mp4").exists()
    assert app.confirm_messages and "разрешить только эту операцию" in app.confirm_messages[0]
    assert app.cfg["tools_modify_enabled"] is False  # настройка не изменилась


def test_model_cannot_use_the_one_time_permission(tmp_path):
    """Вызов от модели (не из текста пользователя) при выключенной настройке отклоняется."""
    import tools
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "a.txt").write_text("x", encoding="utf-8")
    result = tools.execute_tool(
        "sort_files_by_type", {"path": str(folder), "per_file": True},
        {"tools_modify_enabled": False, "active_context_paths": [str(folder)]}, lambda m: True,
    )
    assert result["ok"] is False
    assert (folder / "a.txt").exists()
