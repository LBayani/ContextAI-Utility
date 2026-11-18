"""Тесты сценария «два клика»: запуск из меню, аннотация, удержание модели."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))


# ─── Аргументы запуска и очередь запросов ────────────────────────────────────

def test_parse_launch_args():
    from app import parse_launch_args
    assert parse_launch_args(["--run", "annotate", "C:\\Папка"]) == {
        "paths": ["C:\\Папка"], "run": "annotate", "tray": False,
    }
    assert parse_launch_args(["--tray"])["tray"] is True
    assert parse_launch_args(["--debug", "a.txt", "b.txt"])["paths"] == ["a.txt", "b.txt"]


def test_burst_of_explorer_processes_is_merged(tmp_path, monkeypatch):
    import app
    import config
    monkeypatch.setattr(config, "IPC_DIR", tmp_path)
    monkeypatch.setattr(config, "SHOW_FLAG_FILE", tmp_path / "show_window.flag")
    # Проводник запускает по процессу на каждый выделенный файл.
    for name in ("a.txt", "b.txt", "a.txt"):
        app.post_launch_request({"paths": [name], "run": "annotate"})
    merged = app.merge_launch_requests(app.drain_launch_requests())
    assert merged == {"paths": ["a.txt", "b.txt"], "run": "annotate"}


def test_autostart_command_starts_hidden_in_tray():
    from app import autostart_command
    cmd = autostart_command()
    assert cmd.endswith("--tray")
    assert "python.exe" not in cmd.lower() or "pythonw" in cmd.lower()


# ─── Удержание модели в видеопамяти ──────────────────────────────────────────

def test_shared_gpu_caps_keep_alive():
    from agent import effective_keep_alive
    assert effective_keep_alive({"profile": {"keep_alive": "60m"}}) == "5m"
    assert effective_keep_alive({"profile": {"keep_alive": "2m"}}) == "2m"
    assert effective_keep_alive({"profile": {"keep_alive": "60m"}, "share_gpu": False}) == "60m"


def test_disable_tools_sends_no_tool_schemas(monkeypatch):
    import agent
    sent = {}

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self): pass
        def iter_lines(self):
            yield '{"message": {"content": "ok"}, "done": true}'

    class FakeClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def stream(self, method, url, json):
            sent.update(json)
            return FakeResponse()

    monkeypatch.setattr(agent.httpx, "Client", FakeClient)
    a = agent.Agent({"disable_tools": True, "capabilities": {"available": True, "tools": True}})
    a.stream_chat([{"role": "user", "content": "hi"}], lambda t: None, lambda t: None,
                  lambda n, a: {}, lambda s: None, lambda e: None)
    assert "tools" not in sent


# ─── Аннотация файлов ────────────────────────────────────────────────────────

def test_annotation_block_includes_text_excerpts(tmp_path):
    import context
    (tmp_path / "notes.txt").write_text("Список покупок: молоко, хлеб", encoding="utf-8")
    (tmp_path / "photo.jpg").write_bytes(b"\xff\xd8\xff\x00\x00binary")
    (tmp_path / ".hidden").write_text("x", encoding="utf-8")
    block, count = context.build_annotation_block([str(tmp_path)])
    assert count == 2
    assert "<untrusted_context>" in block and "</untrusted_context>" in block
    assert "Список покупок" in block
    assert "photo.jpg" in block and "не текстовое" in block
    assert ".hidden" not in block


def test_annotation_block_respects_file_limit(tmp_path):
    import context
    for i in range(context.ANNOTATION_MAX_FILES + 5):
        (tmp_path / f"f{i:03}.txt").write_text("x", encoding="utf-8")
    block, count = context.build_annotation_block([str(tmp_path)])
    assert count == context.ANNOTATION_MAX_FILES
    assert "Показаны первые" in block


def _fake_app(cfg):
    from app import ContextAIApp
    sent = []
    app = SimpleNamespace(
        cfg=cfg, context_chips={}, last_save_dir=None,
        send_message=lambda *args, **kwargs: sent.append((args, kwargs)),
    )
    app.run_quick_command = lambda cmd, chips: ContextAIApp.run_quick_command(app, cmd, chips)
    app.save_response = lambda text: ContextAIApp.save_response(app, text)
    return app, sent


def test_annotate_command_runs_without_tools_and_is_saveable(tmp_path):
    import config
    import context
    (tmp_path / "readme.md").write_text("# Проект", encoding="utf-8")
    app, sent = _fake_app({})
    chip = context.ContextInfo(type="files", summary="папка", items=[str(tmp_path)])
    result = app.run_quick_command(config.ANNOTATE_COMMAND, [("c1", chip)])
    assert result == {"ok": True}
    (prompt, contexts), kwargs = sent[0]
    assert "readme.md" in prompt and "# Проект" in prompt
    assert contexts == []  # содержимое уже в запросе
    assert kwargs["disable_tools"] is True
    assert kwargs["deep_thinking"] is False
    assert kwargs["saveable"] is True
    assert app.last_save_dir == str(tmp_path)


def test_annotate_without_files_reports_error():
    import config
    app, sent = _fake_app({})
    result = app.run_quick_command(config.ANNOTATE_COMMAND, [])
    assert result["ok"] is False and sent == []


def test_save_response_never_overwrites(tmp_path):
    app, _ = _fake_app({})
    app.last_save_dir = str(tmp_path)
    (tmp_path / "Аннотации.md").write_text("старое", encoding="utf-8")
    first = app.save_response("новое")
    assert first["ok"] and first["name"] == "Аннотации (2).md"
    assert (tmp_path / "Аннотации.md").read_text(encoding="utf-8") == "старое"
    assert app.save_response("   ")["ok"] is False


def test_launch_request_runs_menu_action(tmp_path):
    from app import ContextAIApp
    import config
    app = ContextAIApp.__new__(ContextAIApp)
    app.cfg = {"quick_commands": [config.ANNOTATE_COMMAND]}
    app.needs_setup = False
    app.context_chips = {}
    calls = []
    app.show_window = lambda: calls.append("show")
    app._js = lambda code: calls.append(code)
    app._toast = lambda msg: calls.append(("toast", msg))
    app.run_quick_command = lambda cmd, chips: calls.append(("run", cmd["id"], len(chips))) or {"ok": True}
    app.handle_launch_request([str(tmp_path)], "annotate")
    assert ("run", "annotate", 1) in calls
    assert any("onContext" in c for c in calls if isinstance(c, str))


# ─── Миграция и подменю Проводника ───────────────────────────────────────────

def test_migration_v2_adds_ids_annotate_and_autostart():
    import config
    data = {"schema_version": 1, "quick_commands": [
        {"name": "Кратко опиши", "prompt": "x", "key": "1"},
        {"name": "Своя", "prompt": "y", "key": "2"},
    ]}
    migrated = config._migrate(data)
    cmds = migrated["quick_commands"]
    assert [c["id"] for c in cmds] == ["annotate", "summary", "cmd2"]
    assert [c["key"] for c in cmds] == ["1", "2", "3"]
    assert migrated["autostart"] is True
    # Повторная миграция ничего не дублирует.
    again = config._migrate(migrated)
    assert [c["id"] for c in again["quick_commands"]] == ["annotate", "summary", "cmd2"]


def test_context_submenu_registers_actions(monkeypatch):
    import context_menu
    from tests.test_core import MockWinreg
    reg = MockWinreg()
    commands = [
        {"id": "annotate", "name": "Аннотация к файлам", "menu": True},
        {"id": "fix", "name": "Исправь", "menu": False},
        {"id": "bad id; rm", "name": "Опасный", "menu": True},
    ]
    ok, _ = context_menu.install(winreg_mod=reg, quick_commands=commands)
    assert ok
    key = context_menu.TARGETS[1][0]
    assert reg.storage[f"HKEY_CURRENT_USER\\{key}"]["SubCommands"] == ""
    annotate_cmd = reg.storage[f"HKEY_CURRENT_USER\\{key}\\shell\\01_annotate\\command"][""]
    assert "--run annotate" in annotate_cmd and annotate_cmd.endswith('"%1"')
    ask_cmd = reg.storage[f"HKEY_CURRENT_USER\\{key}\\shell\\02_ask\\command"][""]
    assert "--run" not in ask_cmd
    assert not any("bad id" in k or "fix" in k for k in reg.storage)
    assert context_menu.check_status(winreg_mod=reg, quick_commands=commands)["all_installed"]
    ok, _ = context_menu.uninstall(winreg_mod=reg, quick_commands=commands)
    assert ok and not any(key in k for k in reg.storage)


def test_global_hotkeys_are_off_by_default():
    import config
    assert config.DEFAULT_CONFIG["hotkeys_enabled"] is False
    migrated = config._migrate({"schema_version": 2, "hotkeys_enabled": True})
    assert migrated["hotkeys_enabled"] is False  # v3: только меню ПКМ


def test_set_hotkey_refused_when_hotkeys_disabled():
    from types import SimpleNamespace
    from app import JSBridge
    bridge = JSBridge(SimpleNamespace(_serializable=True, cfg={"hotkeys_enabled": False}))
    assert bridge.set_hotkey(["ctrl", "alt"], "space")["ok"] is False
