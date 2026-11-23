"""Создание папок и текстовых файлов по просьбе пользователя."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def _cfg(folder, enabled=True):
    return {"tools_modify_enabled": enabled, "active_context_paths": [str(folder)], "whitelist_roots": []}


def test_create_folder_and_file_after_confirmation(tmp_path):
    import tools
    asked = []
    confirm = lambda msg: asked.append(msg) or True  # noqa: E731
    r1 = tools.execute_tool("create_folder", {"path": str(tmp_path / "Архив")}, _cfg(tmp_path), confirm)
    r2 = tools.execute_tool("write_text_file",
                            {"path": str(tmp_path / "заметки.txt"), "content": "Купить хлеб"}, _cfg(tmp_path), confirm)
    assert r1["ok"] and r2["ok"]
    assert (tmp_path / "Архив").is_dir()
    assert (tmp_path / "заметки.txt").read_text(encoding="utf-8") == "Купить хлеб"
    assert "Создать папку" in asked[0] and "Купить хлеб" in asked[1]


def test_name_whitespace_is_trimmed(tmp_path):
    import tools
    r = tools.execute_tool("write_text_file", {"path": str(tmp_path) + "\\ заметки.txt ", "content": "x"},
                           _cfg(tmp_path), lambda m: True)
    assert r["ok"], r
    assert (tmp_path / "заметки.txt").exists()


def test_existing_file_is_never_overwritten(tmp_path):
    import tools
    (tmp_path / "a.txt").write_text("старое", encoding="utf-8")
    r = tools.execute_tool("write_text_file", {"path": str(tmp_path / "a.txt"), "content": "новое"},
                           _cfg(tmp_path), lambda m: True)
    assert r["ok"] is False
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "старое"


def test_declined_or_disabled_creates_nothing(tmp_path):
    import tools
    r1 = tools.execute_tool("create_folder", {"path": str(tmp_path / "X")}, _cfg(tmp_path), lambda m: False)
    r2 = tools.execute_tool("create_folder", {"path": str(tmp_path / "Y")}, _cfg(tmp_path, enabled=False), lambda m: True)
    assert not r1["ok"] and not r2["ok"]
    assert not (tmp_path / "X").exists() and not (tmp_path / "Y").exists()


def test_cannot_create_outside_allowed_folders(tmp_path):
    import tools
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    r = tools.execute_tool("write_text_file", {"path": str(tmp_path / "outside.txt"), "content": "x"},
                           _cfg(allowed), lambda m: True)
    assert r["ok"] is False and not (tmp_path / "outside.txt").exists()


def test_create_tools_hidden_when_modify_disabled():
    """При выключенном изменении файлов модель вообще не видит инструментов создания."""
    import agent
    sent = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self): pass
        def iter_lines(self): yield '{"message": {"content": "ok"}, "done": true}'

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def stream(self, method, url, json): sent.update(json); return Resp()

    original = agent.httpx.Client
    agent.httpx.Client = Client
    try:
        for enabled in (False, True):
            sent.clear()
            agent.Agent({"tools_modify_enabled": enabled, "capabilities": {"available": True, "tools": True}}).stream_chat(
                [{"role": "user", "content": "hi"}], lambda t: None, lambda t: None,
                lambda n, a: {}, lambda s: None, lambda e: None)
            names = {t["function"]["name"] for t in sent.get("tools", [])}
            assert ("write_text_file" in names) is enabled and ("create_folder" in names) is enabled
    finally:
        agent.httpx.Client = original


def test_echoed_context_block_is_stripped_in_ui():
    js = (Path(__file__).parent.parent / "ui" / "app.js").read_text(encoding="utf-8")
    assert "CONTEXT_ECHO_RE" in js and "visibleResponse()" in js


def test_create_folders_batch_single_confirmation(tmp_path):
    import tools
    asked = []
    paths = [str(tmp_path / str(i)) for i in range(1, 11)]
    r = tools.execute_tool("create_folders", {"paths": paths}, _cfg(tmp_path), lambda m: asked.append(m) or True)
    assert r["ok"], r
    assert len(asked) == 1 and "Создать папки (10)" in asked[0]
    assert all((tmp_path / str(i)).is_dir() for i in range(1, 11))


def test_create_folders_rejects_existing_without_partial_work(tmp_path):
    import tools
    (tmp_path / "3").mkdir()
    r = tools.execute_tool("create_folders", {"paths": [str(tmp_path / "1"), str(tmp_path / "3")]},
                           _cfg(tmp_path), lambda m: True)
    assert r["ok"] is False and not (tmp_path / "1").exists()


def _app_with_answers(answers, cfg):
    import threading
    from app import ContextAIApp
    app = ContextAIApp.__new__(ContextAIApp)
    app.cfg = cfg
    app.context_chips = {}
    app.current_agent = None
    app._js = lambda code: None
    app._save_history = lambda *a, **k: None
    app.asked = []

    def fake_ask(msg, agent, timeout=120.0, allow_all=False):
        app.asked.append((msg, allow_all))
        return answers.pop(0)
    app._ask_confirm = fake_ask
    app._threading = threading
    return app


def test_approve_all_skips_further_creation_confirms(tmp_path, monkeypatch):
    """Модель создаёт 4 папки по одной: после «Выполнить все» больше не спрашиваем."""
    import json
    import threading
    import agent as agent_module
    calls = [{"function": {"name": "create_folder", "arguments": {"path": str(tmp_path / str(i))}}} for i in range(4)]
    replies = [
        json.dumps({"message": {"content": "", "tool_calls": calls}, "done": True}),
        json.dumps({"message": {"content": "Готово"}, "done": True}),
    ]

    class Resp:
        def __init__(self, line): self.line = line
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self): pass
        def iter_lines(self): yield self.line

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def stream(self, method, url, json): return Resp(replies.pop(0))

    monkeypatch.setattr(agent_module.httpx, "Client", Client)
    app = _app_with_answers(["all"], {
        "tools_modify_enabled": True, "whitelist_roots": [str(tmp_path)],
        "capabilities": {"available": True, "tools": True},
    })
    before = set(threading.enumerate())
    app.send_message("создай 4 папки", [])
    for t in set(threading.enumerate()) - before:
        t.join(10)
    assert len(app.asked) == 1 and app.asked[0][1] is True  # спросили один раз, с кнопкой «все»
    assert all((tmp_path / str(i)).is_dir() for i in range(4))


def test_destructive_tools_never_offer_approve_all():
    from app import CREATION_TOOLS
    assert "delete_to_recycle_bin" not in CREATION_TOOLS
    assert "move_file" not in CREATION_TOOLS and "sort_files_by_type" not in CREATION_TOOLS
