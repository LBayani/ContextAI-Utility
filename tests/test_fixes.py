"""Регрессионные тесты для исправлений по итогам ревью."""
import copy
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


# ─── Анти-зацикливание ───────────────────────────────────────────────────────

class TestLoopDetector:
    INTRO = ("Вот сравнение моделей по основным параметрам, которые важны для локального "
             "запуска на домашнем компьютере с видеокартой среднего уровня:\n\n")

    def test_markdown_table_is_not_a_loop(self):
        from agent import _check_ngram_loop
        table = ("| Модель | Размер | Скорость | Качество | Память |\n"
                 "| --- | --- | --- | --- | --- |\n"
                 "| qwen3 | 2B | 80 | 7 | 3 ГБ |\n")
        assert not _check_ngram_loop(self.INTRO + table)

    def test_short_numeric_runs_are_not_a_loop(self):
        from agent import _check_ngram_loop
        assert not _check_ngram_loop(self.INTRO + "matrix = [0 0 0 0 0 0]")

    def test_real_loop_is_detected(self):
        from agent import _check_ngram_loop
        assert _check_ngram_loop(self.INTRO + "я не знаю что сказать дальше " * 6)
        assert _check_ngram_loop(self.INTRO + "снова " * 20)

    def test_only_tail_is_scanned(self):
        from agent import _check_ngram_loop, _LOOP_TAIL_CHARS
        looped_head = "повтор фразы раз два три " * 30
        fresh_tail = " ".join(f"слово{i}" for i in range(_LOOP_TAIL_CHARS // 5))
        assert not _check_ngram_loop(looped_head + fresh_tail)


# ─── Хоткеи ──────────────────────────────────────────────────────────────────

class TestHotkeys:
    def test_oem_keys_use_correct_virtual_codes(self):
        from app import _vk_code
        assert _vk_code(",") == 0xBC          # не 0x2C (PrintScreen)
        assert _vk_code("comma") == 0xBC
        assert _vk_code("space") == 0x20
        assert _vk_code("f12") == 0x7B
        assert _vk_code("k") == ord("K")
        assert _vk_code("7") == ord("7")
        assert _vk_code("unknownkey") is None

    def test_hotkey_without_ctrl_or_alt_is_rejected(self):
        from app import validate_hotkey
        assert validate_hotkey([], ",")
        assert validate_hotkey(["shift"], "a")
        assert validate_hotkey(["ctrl"], "nosuchkey")
        assert validate_hotkey(["ctrl", "alt"], "space") is None

    def test_effective_hotkey_falls_back_to_default(self):
        from app import _effective_hotkey, DEFAULT_HOTKEY
        assert _effective_hotkey({"modifiers": [], "key": ","}, DEFAULT_HOTKEY) == DEFAULT_HOTKEY
        custom = {"modifiers": ["ctrl", "shift"], "key": "k"}
        assert _effective_hotkey(custom, DEFAULT_HOTKEY) == custom

    def test_describe_hotkey(self):
        from app import describe_hotkey
        assert describe_hotkey({"modifiers": ["ctrl", "alt"], "key": "space"}) == "Ctrl+Alt+Space"


# ─── Конфиг ──────────────────────────────────────────────────────────────────

class TestConfig:
    def test_migration_resets_broken_hotkey_and_renames_flash_attention(self):
        import config
        data = {
            "hotkey": {"modifiers": [], "key": ","},
            "profile": {"server_env": {"FLASH_ATTENTION": "1"}},
        }
        migrated = config._migrate(data)
        assert migrated["hotkey"] == config.DEFAULT_CONFIG["hotkey"]
        assert migrated["profile"]["server_env"] == {"OLLAMA_FLASH_ATTENTION": "1"}

    def test_load_does_not_share_nested_defaults(self, tmp_path, monkeypatch):
        import config
        snapshot = copy.deepcopy(config.DEFAULT_CONFIG)
        monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "missing.json")
        monkeypatch.setattr(config, "CONFIG_BACKUP", tmp_path / "missing.backup.json")
        monkeypatch.setattr(config, "_ensure_dirs", lambda: None)
        loaded = config.load()
        loaded["quick_commands"].append({"name": "x", "prompt": "y"})
        loaded["whitelist_roots"].append("C:\\tmp")
        assert config.DEFAULT_CONFIG == snapshot


# ─── Файловые инструменты ────────────────────────────────────────────────────

class TestFileTools:
    def _cfg(self, root, modify=True):
        return {"whitelist_roots": [str(root)], "tools_modify_enabled": modify}

    def test_system_deny_is_path_aware(self):
        from tools import _is_within
        assert _is_within(Path("C:/Program Files/App"), "C:\\Program Files")
        assert not _is_within(Path("C:/Program Files Data/App"), "C:\\Program Files")

    def test_cannot_delete_whitelist_root(self, tmp_path):
        from tools import execute_tool
        res = execute_tool("delete_to_recycle_bin", {"paths": [str(tmp_path)]},
                           self._cfg(tmp_path), lambda _m: True)
        assert not res["ok"]
        assert tmp_path.exists()

    def test_cannot_move_whitelist_root(self, tmp_path):
        from tools import execute_tool
        res = execute_tool("move_file", {"src": str(tmp_path), "dst": str(tmp_path / "x")},
                           self._cfg(tmp_path), lambda _m: True)
        assert not res["ok"]

    def test_delete_rechecks_path_after_confirmation(self, tmp_path, monkeypatch):
        import tools
        victim = tmp_path / "a.txt"
        victim.write_text("x", encoding="utf-8")
        trashed = []
        monkeypatch.setattr(tools.send2trash, "send2trash", trashed.append)
        cfg = self._cfg(tmp_path)

        def confirm(_msg):
            # Пока пользователь думал, белый список сузился.
            cfg["whitelist_roots"] = [str(tmp_path / "other")]
            return True

        res = tools.execute_tool("delete_to_recycle_bin", {"paths": [str(victim)]}, cfg, confirm)
        assert not res["ok"]
        assert trashed == []

    def test_read_text_file_reads_only_requested_chars(self, tmp_path):
        from tools import execute_tool
        big = tmp_path / "big.txt"
        big.write_text("a" * 50_000, encoding="utf-8")
        res = execute_tool("read_text_file", {"path": str(big), "max_chars": 100},
                           self._cfg(tmp_path, False))
        assert res["ok"]
        assert len(res["data"]["content"]) == 100
        assert res["data"]["truncated"] is True

    def test_search_files_is_limited_and_rejects_parent_patterns(self, tmp_path):
        from tools import execute_tool, _SEARCH_LIMIT
        for i in range(_SEARCH_LIMIT + 20):
            (tmp_path / f"f{i}.txt").write_text("", encoding="utf-8")
        cfg = self._cfg(tmp_path, False)
        res = execute_tool("search_files", {"root": str(tmp_path), "pattern": "*.txt"}, cfg)
        assert res["ok"] and res["data"]["count"] == _SEARCH_LIMIT and res["data"]["truncated"]
        bad = execute_tool("search_files", {"root": str(tmp_path), "pattern": "../*"}, cfg)
        assert not bad["ok"]


# ─── Подтверждения ───────────────────────────────────────────────────────────

class _FakeAgent:
    def __init__(self):
        self.stopped = False

    def _stop(self):
        return self.stopped


def _make_app():
    from app import ContextAIApp
    app = ContextAIApp.__new__(ContextAIApp)
    app._confirm_lock = threading.Lock()
    app._confirm_seq = 0
    app._pending_confirm = None
    app.js_calls = []
    app._js = app.js_calls.append
    return app


def _wait_pending(app, timeout=2.0):
    deadline = time.monotonic() + timeout
    while app._pending_confirm is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert app._pending_confirm is not None


class TestConfirmations:
    def test_confirm_returns_user_answer(self):
        app, agent, answer = _make_app(), _FakeAgent(), []
        t = threading.Thread(target=lambda: answer.append(app._ask_confirm("ok?", agent, timeout=5)))
        t.start()
        _wait_pending(app)
        app._confirm_result(True, app._pending_confirm["id"])
        t.join(2)
        assert answer == [True]

    def test_stale_answer_is_ignored(self):
        app, agent, answer = _make_app(), _FakeAgent(), []
        t = threading.Thread(target=lambda: answer.append(app._ask_confirm("ok?", agent, timeout=1)))
        t.start()
        _wait_pending(app)
        app._confirm_result(True, app._pending_confirm["id"] + 100)  # ответ на старый диалог
        t.join(3)
        assert answer == [False]

    def test_stop_releases_pending_confirm(self):
        app, agent, answer = _make_app(), _FakeAgent(), []
        t = threading.Thread(target=lambda: answer.append(app._ask_confirm("ok?", agent, timeout=60)))
        start = time.monotonic()
        t.start()
        _wait_pending(app)
        agent.stopped = True
        t.join(3)
        assert answer == [False]
        assert time.monotonic() - start < 3
        assert any("cancelConfirm" in call for call in app.js_calls)


# ─── UI: сырой HTML из ответа модели не исполняется ─────────────────────────

def test_ui_markdown_is_sanitized():
    root = Path(__file__).parent.parent / "ui"
    js = (root / "app.js").read_text(encoding="utf-8")
    assert "sanitizeTree(template.content)" in js
    assert "html(token)" in js
    assert "Content-Security-Policy" in (root / "index.html").read_text(encoding="utf-8")


# ─── Контекстное меню и сигнал второму экземпляру ────────────────────────────

def test_context_menu_from_sources_ignores_stale_dist_build():
    import context_menu
    cmd = context_menu.get_command_string("%1")
    assert "dist" not in cmd.lower()
    assert cmd.endswith(f'"{context_menu.APP_PY.resolve()}" "%1"')


def test_context_menu_frozen_registers_exe_without_app_py(monkeypatch, tmp_path):
    import context_menu
    exe = tmp_path / "ContextAI.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert context_menu.get_command_string("%V") == f'"{exe.resolve()}" "%V"'


def test_show_flag_does_not_depend_on_portable_data_dir():
    import config
    assert config.SHOW_FLAG_FILE.parent == config.IPC_DIR
    assert config.DATA_DIR not in config.SHOW_FLAG_FILE.parents or config.IPC_DIR == config.DATA_DIR
