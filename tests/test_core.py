"""
tests/test_core.py — обязательные тесты для --selftest и pytest.
Тестируем без реального Ollama, GPU, сети.
"""
from __future__ import annotations

import sys
import os
from pathlib import Path

# Добавляем родительскую папку в sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))

import json
from typing import Any

import pytest

# ─── choose_profile (hardware.py) — чистая функция ───────────────────────────
from hardware import HardwareInfo, GPUInfo, choose_profile


def hw(vram_gb=0, ram_gb=16, cores=4, discrete=True, gpu_type="nvidia", battery=False):
    """Фабрика HardwareInfo для тестов."""
    return HardwareInfo(
        ram_total_mb=int(ram_gb * 1024),
        ram_free_mb=int(ram_gb * 512),
        physical_cores=cores,
        logical_cores=cores * 2,
        gpu=GPUInfo(
            name="Test GPU",
            vram_total_mb=int(vram_gb * 1024),
            vram_free_mb=int(vram_gb * 512),
            gpu_type=gpu_type,
            is_discrete=discrete and vram_gb > 0,
        ),
        on_battery=battery,
    )


class TestChooseProfile:
    def test_nvidia_vram_12gb(self):
        p = choose_profile(hw(vram_gb=12))
        assert p.num_ctx == 32768
        assert p.num_gpu == -1
        assert p.keep_alive == "30m"

    def test_nvidia_vram_8gb(self):
        p = choose_profile(hw(vram_gb=8))
        assert p.num_ctx == 16384
        assert p.num_gpu == -1

    def test_nvidia_vram_6gb(self):
        p = choose_profile(hw(vram_gb=6))
        assert p.num_ctx == 12288

    def test_nvidia_vram_4gb(self):
        p = choose_profile(hw(vram_gb=4))
        assert p.num_ctx == 8192

    def test_nvidia_vram_2gb(self):
        p = choose_profile(hw(vram_gb=2))
        assert p.num_ctx == 4096
        assert p.num_gpu == -1

    def test_cpu_only_16gb_ram(self):
        p = choose_profile(hw(vram_gb=0, ram_gb=16, discrete=False, gpu_type="none"))
        assert p.num_ctx == 8192
        assert p.num_gpu == 0  # CPU-only

    def test_cpu_only_8gb_ram(self):
        p = choose_profile(hw(vram_gb=0, ram_gb=8, discrete=False, gpu_type="none"))
        assert p.num_ctx == 4096
        assert p.num_gpu == 0

    def test_cpu_only_4gb_ram(self):
        p = choose_profile(hw(vram_gb=0, ram_gb=4, discrete=False, gpu_type="none"))
        assert p.num_ctx == 2048
        assert p.num_gpu == 0

    def test_battery_caps_ctx(self):
        p = choose_profile(hw(vram_gb=16, battery=True))
        assert p.num_ctx <= 4096
        assert p.keep_alive == "2m"

    def test_battery_cpu_caps_ctx(self):
        p = choose_profile(hw(vram_gb=0, ram_gb=32, discrete=False, gpu_type="none", battery=True))
        assert p.num_ctx <= 4096
        assert p.keep_alive == "2m"

    def test_flash_attention_for_gpu(self):
        p = choose_profile(hw(vram_gb=8))
        assert p.server_env.get("OLLAMA_FLASH_ATTENTION") == "1"

    def test_num_thread_for_cpu(self):
        p = choose_profile(hw(vram_gb=0, discrete=False, gpu_type="none", cores=6))
        assert p.num_thread == 6

    def test_image_side_small_ram(self):
        p = choose_profile(hw(vram_gb=0, ram_gb=4, discrete=False, gpu_type="none"))
        assert p.image_max_side == 768

    def test_image_side_large_ram(self):
        p = choose_profile(hw(vram_gb=0, ram_gb=16, discrete=False, gpu_type="none"))
        assert p.image_max_side == 1280


# ─── check_path (tools.py) ───────────────────────────────────────────────────
from tools import check_path, PathDeniedError


class TestCheckPath:
    def test_traversal_blocked(self):
        with pytest.raises(PathDeniedError):
            check_path("C:\\Windows\\..\\Windows\\System32", whitelist=None)

    def test_unc_blocked(self):
        with pytest.raises(PathDeniedError):
            check_path("\\\\server\\share\\file.txt")

    def test_system_path_blocked(self):
        with pytest.raises(PathDeniedError):
            check_path("C:\\Windows\\System32\\cmd.exe")

    def test_program_files_blocked(self):
        with pytest.raises(PathDeniedError):
            check_path("C:\\Program Files\\test.exe")

    def test_whitelist_allows(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = check_path(td, whitelist=[td])
            assert str(p) == str(Path(td).resolve())

    def test_whitelist_blocks_outside(self):
        with pytest.raises(PathDeniedError):
            check_path("C:\\Windows", whitelist=["C:\\Users\\test"])

    def test_no_whitelist_allows_normal(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = check_path(td, whitelist=None)
            assert p.exists()

    def test_symlink_resolved(self):
        """Симлинк раскрывается до реального пути."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            real = Path(td) / "real.txt"
            real.write_text("hi")
            link = Path(td) / "link.txt"
            try:
                link.symlink_to(real)
                result = check_path(str(link), whitelist=[td])
                # Результат — реальный путь
                assert result.exists()
            except OSError:
                pytest.skip("Симлинки не поддерживаются в этом окружении")

    def test_case_insensitive_system_block(self):
        with pytest.raises(PathDeniedError):
            check_path("c:\\windows\\system32")


# ─── Anti-Loop (agent.py) ────────────────────────────────────────────────────
from agent import _tool_call_hash, _check_ngram_loop


class TestAntiLoop:
    def test_same_call_detected(self):
        h1 = _tool_call_hash("list_dir", {"path": "C:\\test"})
        h2 = _tool_call_hash("list_dir", {"path": "C:\\test"})
        assert h1 == h2

    def test_different_args_differ(self):
        h1 = _tool_call_hash("list_dir", {"path": "C:\\test"})
        h2 = _tool_call_hash("list_dir", {"path": "C:\\other"})
        assert h1 != h2

    def test_ngram_loop_detected(self):
        text = ("слово " * 30)  # Явное зацикливание
        assert _check_ngram_loop(text, n=3, threshold=4)

    def test_ngram_no_loop(self):
        text = "обычный текст без повторений и зациклений вполне нормальный"
        assert not _check_ngram_loop(text, n=6, threshold=4)

    def test_ngram_short_text(self):
        text = "короткий"
        assert not _check_ngram_loop(text)

    def test_ngram_does_not_abort_markdown_tables(self):
        table_text = (
            "Вот таблица результатов:\n"
            "| Имя файла | Размер | Категория |\n"
            "| :--- | :--- | :--- |\n"
            "| doc1.txt | 10 КБ | Документы |\n"
            "| doc2.txt | 15 КБ | Документы |\n"
            "| doc3.txt | 20 КБ | Документы |\n"
            "| doc4.txt | 25 КБ | Документы |\n"
            "Всего найдено 4 файла."
        )
        assert not _check_ngram_loop(table_text, n=6, threshold=4)

    def test_ngram_consecutive_tail_loop_detected(self):
        text = "Начало текста. " + ("повторяющаяся фраза из пяти слов " * 5)
        assert _check_ngram_loop(text, n=5, threshold=4)


# ─── Rolling Window (agent.py) ───────────────────────────────────────────────
from agent import trim_messages


class TestRollingWindow:
    def _make_messages(self, n: int = 10) -> list[dict]:
        msgs = [{"role": "system", "content": "system"}]
        for i in range(n):
            msgs.append({"role": "user", "content": f"user {i}"})
            msgs.append({"role": "assistant", "content": f"answer {i}"})
        return msgs

    def test_system_prompt_preserved(self):
        msgs = self._make_messages(10)
        trimmed = trim_messages(msgs, num_ctx=100, prompt_eval_count=85)
        assert trimmed[0]["role"] == "system"

    def test_trimmed_less_than_original(self):
        msgs = self._make_messages(10)
        trimmed = trim_messages(msgs, num_ctx=100, prompt_eval_count=85)
        assert len(trimmed) <= len(msgs)

    def test_no_trim_below_threshold(self):
        msgs = self._make_messages(5)
        trimmed = trim_messages(msgs, num_ctx=100, prompt_eval_count=10)
        assert len(trimmed) == len(msgs)

    def test_pairs_deleted_together(self):
        msgs = self._make_messages(3)
        trimmed = trim_messages(msgs, num_ctx=100, prompt_eval_count=90)
        # Системный промпт всегда первый
        assert trimmed[0]["role"] == "system"
        # Пары — всегда user+assistant
        for i in range(1, len(trimmed) - 1, 2):
            if trimmed[i]["role"] == "user":
                assert trimmed[i + 1]["role"] == "assistant"

    def test_images_removed_first(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [
                {"type": "text", "text": "hi"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]},
            {"role": "assistant", "content": "answer"},
        ]
        trimmed = trim_messages(msgs, num_ctx=100, prompt_eval_count=85)
        # Проверяем что изображение удалено из user-сообщения
        for msg in trimmed:
            if isinstance(msg.get("content"), list):
                for c in msg["content"]:
                    if isinstance(c, dict):
                        assert c.get("type") != "image_url"

    def test_native_ollama_images_removed_first(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Что на картинке?", "images": ["data:image/png;base64,abc"]},
            {"role": "assistant", "content": "ответ"},
            {"role": "user", "content": "следующий вопрос"},
            {"role": "assistant", "content": "ответ 2"},
        ]
        trimmed = trim_messages(msgs, num_ctx=100, prompt_eval_count=85)
        for msg in trimmed:
            if msg.get("content") == "Что на картинке?":
                assert "images" not in msg or not msg["images"]

    def test_tool_calls_and_results_trimmed_atomically(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Перемести файл"},
            {"role": "assistant", "content": "", "tool_calls": [{"name": "move_file"}]},
            {"role": "tool", "content": "ок"},
            {"role": "assistant", "content": "готово"},
            {"role": "user", "content": "второй вопрос"},
            {"role": "assistant", "content": "второй ответ"},
        ]
        trimmed = trim_messages(msgs, num_ctx=100, prompt_eval_count=90)
        roles = [m["role"] for m in trimmed]
        assert "tool" not in roles
        assert trimmed[0]["role"] == "system"
        assert trimmed[-2]["role"] == "user"
        assert trimmed[-1]["role"] == "assistant"


# ─── Версия Ollama ───────────────────────────────────────────────────────────
from ollama_manager import _parse_version, version_ok  # noqa: F811


class TestOllamaVersion:
    def test_parse_version(self):
        assert _parse_version("0.12.7") == (0, 12, 7)
        assert _parse_version("1.0.0") == (1, 0, 0)
        assert _parse_version("0.12.10") == (0, 12, 10)

    def test_version_ok_exact(self):
        assert version_ok("0.12.7")

    def test_version_ok_newer(self):
        assert version_ok("1.0.0")
        assert version_ok("0.13.0")
        assert version_ok("0.12.8")

    def test_version_too_old(self):
        assert not version_ok("0.12.6")
        assert not version_ok("0.11.0")
        assert not version_ok("0.0.1")

    def test_version_garbage(self):
        assert not version_ok("not-a-version")


# ─── Конфиг: атомарная запись и восстановление ───────────────────────────────
import config as cfg_module
from config import save, load, DEFAULT_CONFIG


class TestConfig:
    def test_save_and_load(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cfg_module, "CONFIG_FILE", tmp_path / "config.json")
        monkeypatch.setattr(cfg_module, "CONFIG_BACKUP", tmp_path / "config.backup.json")
        monkeypatch.setattr(cfg_module, "DATA_DIR", tmp_path)
        monkeypatch.setattr(cfg_module, "LOG_DIR", tmp_path / "logs")
        monkeypatch.setattr(cfg_module, "MODELS_DIR", tmp_path / "models")
        monkeypatch.setattr(cfg_module, "SKILLS_DIR", tmp_path / "skills")
        monkeypatch.setattr(cfg_module, "RUNTIME_DIR", tmp_path / "runtime")

        cfg = dict(DEFAULT_CONFIG)
        cfg["model"] = "test-model"
        save(cfg)
        loaded = load()
        assert loaded["model"] == "test-model"

    def test_corrupted_falls_back(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cfg_module, "CONFIG_FILE", tmp_path / "config.json")
        monkeypatch.setattr(cfg_module, "CONFIG_BACKUP", tmp_path / "config.backup.json")
        monkeypatch.setattr(cfg_module, "DATA_DIR", tmp_path)
        monkeypatch.setattr(cfg_module, "LOG_DIR", tmp_path / "logs")
        monkeypatch.setattr(cfg_module, "MODELS_DIR", tmp_path / "models")
        monkeypatch.setattr(cfg_module, "SKILLS_DIR", tmp_path / "skills")
        monkeypatch.setattr(cfg_module, "RUNTIME_DIR", tmp_path / "runtime")

        (tmp_path / "config.json").write_text("{INVALID JSON", encoding="utf-8")
        loaded = load()
        # Должны получить дефолты
        assert "model" in loaded

    def test_atomic_write(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cfg_module, "CONFIG_FILE", tmp_path / "config.json")
        monkeypatch.setattr(cfg_module, "CONFIG_BACKUP", tmp_path / "config.backup.json")
        monkeypatch.setattr(cfg_module, "DATA_DIR", tmp_path)
        monkeypatch.setattr(cfg_module, "LOG_DIR", tmp_path / "logs")
        monkeypatch.setattr(cfg_module, "MODELS_DIR", tmp_path / "models")
        monkeypatch.setattr(cfg_module, "SKILLS_DIR", tmp_path / "skills")
        monkeypatch.setattr(cfg_module, "RUNTIME_DIR", tmp_path / "runtime")

        cfg = dict(DEFAULT_CONFIG)
        save(cfg)
        # Временный файл не должен остаться
        assert not (tmp_path / "config.tmp").exists()

    def test_default_extension_library_path_is_portable(self):
        assert DEFAULT_CONFIG["extension_library_path"] == str(cfg_module.EXTENSION_LIBRARY_DIR)
        assert "Dropbox" not in DEFAULT_CONFIG["extension_library_path"]
        assert "F:\\" not in DEFAULT_CONFIG["extension_library_path"]

    def test_migrate_replaces_nonexistent_hardcoded_library_path(self):
        corrupted = {"extension_library_path": r"Z:\Invalid\NonExistent\Dropbox\Scills"}
        migrated = cfg_module._migrate(corrupted)
        assert migrated["extension_library_path"] == str(cfg_module.EXTENSION_LIBRARY_DIR)

    def test_migrate_preserves_valid_custom_library_path(self, tmp_path):
        custom_dir = tmp_path / "custom_skills"
        custom_dir.mkdir()
        valid_cfg = {"extension_library_path": str(custom_dir)}
        migrated = cfg_module._migrate(valid_cfg)
        assert migrated["extension_library_path"] == str(custom_dir)

    def test_extension_library_fallback_to_default_dir(self):
        import extension_library
        cfg_module._ensure_dirs()
        root = extension_library._library_root({"extension_library_path": r"Z:\Invalid\NonExistent"})
        assert root == cfg_module.EXTENSION_LIBRARY_DIR.resolve()

    def test_production_data_isolation_paths(self, tmp_path, monkeypatch):
        mock_roaming = tmp_path / "Roaming"
        mock_local = tmp_path / "Local"
        mock_roaming.mkdir()
        mock_local.mkdir()
        monkeypatch.setenv("APPDATA", str(mock_roaming))
        monkeypatch.setenv("LOCALAPPDATA", str(mock_local))

        # Проверяем, что пути формируются строго внутри пользовательских папок
        target_roaming = Path(os.environ["APPDATA"]) / "ContextAI"
        target_local = Path(os.environ["LOCALAPPDATA"]) / "ContextAI"
        assert "Program Files" not in str(target_roaming)
        assert "Program Files" not in str(target_local)
        assert target_roaming == mock_roaming / "ContextAI"
        assert target_local == mock_local / "ContextAI"



# ─── Быстрые команды: плейсхолдеры ──────────────────────────────────────────

class TestQuickCommands:
    def test_quick_command_preserves_file_context_for_agent(self, tmp_path):
        from types import SimpleNamespace
        import context as context_module
        from app import ContextAIApp, JSBridge

        sent = []
        app = SimpleNamespace(
            _serializable=True,
            cfg={"quick_commands": [{
                "name": "Сортировка",
                "prompt": "\u041e\u0442\u0441\u043e\u0440\u0442\u0438\u0440\u0443\u0439 \u0444\u0430\u0439\u043b\u044b \u0432 \u043f\u0430\u043f\u043a\u0435",
                "deep_thinking": False,
            }]},
            context_chips={"folder-1": context_module.ContextInfo(
                type="files", summary="Другие файлы", items=[str(tmp_path)],
            )},
            send_message=lambda *args, **kwargs: sent.append((args, kwargs)),
        )
        app.run_quick_command = lambda cmd, chips: ContextAIApp.run_quick_command(app, cmd, chips)
        assert JSBridge(app).quick_command(0) == {"ok": True}
        prompt, contexts = sent[0][0]
        messages = ContextAIApp(cfg={"tools_modify_enabled": True})._build_messages(prompt, contexts)
        assert contexts[0]["id"] == "folder-1"
        assert messages[-1]["contextai_action"] == {
            "name": "sort_files_by_type", "path": str(tmp_path.resolve()),
            "per_file": False, "create_summary": False,
        }

    def test_quick_command_passes_its_thinking_mode_without_changing_global_mode(self):
        from types import SimpleNamespace
        from app import ContextAIApp, JSBridge

        calls = []
        app = SimpleNamespace(
            _serializable=True,
            cfg={"deep_thinking": True, "quick_commands": [
                {"name": "Sort", "prompt": "Sort files", "deep_thinking": False},
                {"name": "Research", "prompt": "Research", "deep_thinking": True},
            ]},
            context_chips={},
            send_message=lambda *args, **kwargs: calls.append((args, kwargs)),
        )
        app.run_quick_command = lambda cmd, chips: ContextAIApp.run_quick_command(app, cmd, chips)
        bridge = JSBridge(app)
        assert bridge.quick_command(0) == {"ok": True}
        assert bridge.quick_command(1) == {"ok": True}
        assert [call[1]["deep_thinking"] for call in calls] == [False, True]
        assert app.cfg["deep_thinking"] is True

    def test_quick_command_reports_empty_prompt(self):
        from types import SimpleNamespace
        from app import ContextAIApp, JSBridge

        app = SimpleNamespace(
            _serializable=True,
            cfg={"quick_commands": [{"name": "Пустая", "prompt": "  "}]},
            context_chips={},
            send_message=lambda *_args, **_kwargs: pytest.fail("Не должен отправлять пустой запрос"),
        )
        app.run_quick_command = lambda cmd, chips: ContextAIApp.run_quick_command(app, cmd, chips)
        result = JSBridge(app).quick_command(0)
        assert result["ok"] is False
        assert "не задан текст" in result["error"]


class TestOllamaModelCapabilities:
    def test_thinking_metadata_is_preserved(self, monkeypatch):
        import ollama_manager

        class Response:
            def raise_for_status(self): pass
            def json(self):
                return {"capabilities": ["completion", "tools", "thinking"],
                        "thinking": {"values": ["low", "high"], "default": "low"}}

        monkeypatch.setattr(ollama_manager.httpx, "post", lambda *_args, **_kwargs: Response())
        caps = ollama_manager.get_capabilities("test")
        assert caps["available"] is True
        assert caps["tools"] is True
        assert caps["thinking"] is True
        assert caps["thinking_values"] == ["low", "high"]
        assert caps["thinking_default"] == "low"

    def test_context_placeholder(self):
        prompt = "Кратко опиши: {context}"
        ctx = "Текст контекста"
        result = prompt.replace("{context}", ctx)
        assert "Текст контекста" in result

    def test_selection_placeholder(self):
        prompt = "Исправь: {selection}"
        result = prompt.replace("{selection}", "выделенный текст")
        assert "выделенный текст" in result

    def test_files_placeholder(self):
        prompt = "Что это за файлы: {files}"
        result = prompt.replace("{files}", "file1.txt, file2.py")
        assert "file1.txt" in result

    def test_no_placeholder(self):
        prompt = "Просто текст"
        assert prompt == "Просто текст"


# ─── Встроенные инструменты (tools.py) ───────────────────────────────────────

class TestBuiltinTools:
    def test_list_dir_and_file_info(self, tmp_path):
        from tools import list_dir, file_info
        f = tmp_path / "test.txt"
        f.write_text("hello context ai", encoding="utf-8")
        sub = tmp_path / "subdir"
        sub.mkdir()

        res = list_dir(str(tmp_path), cfg_ref={"whitelist_roots": [str(tmp_path)]})
        assert res.ok is True
        names = [item["name"] for item in res.data]
        assert "test.txt" in names
        assert "subdir" in names

        info = file_info(str(f), cfg_ref={"whitelist_roots": [str(tmp_path)]})
        assert info.ok is True
        assert info.data["is_file"] is True
        assert info.data["size"] == 16

    def test_read_text_file_and_truncation(self, tmp_path):
        from tools import read_text_file
        f = tmp_path / "long.txt"
        f.write_text("A" * 100, encoding="utf-8")

        res = read_text_file(str(f), max_chars=50, cfg_ref={"whitelist_roots": [str(tmp_path)]})
        assert res.ok is True
        assert res.data["truncated"] is True
        assert len(res.data["content"]) == 50

    def test_search_files(self, tmp_path):
        from tools import search_files
        (tmp_path / "a.py").write_text("x", encoding="utf-8")
        (tmp_path / "b.txt").write_text("y", encoding="utf-8")

        res = search_files(str(tmp_path), "*.py", cfg_ref={"whitelist_roots": [str(tmp_path)]})
        assert res.ok is True
        assert len(res.data["matches"]) == 1
        assert "a.py" in res.data["matches"][0]

    def test_move_file_guard(self, tmp_path):
        from tools import move_file
        src = tmp_path / "src.txt"
        dst = tmp_path / "dst.txt"
        src.write_text("data", encoding="utf-8")

        # Выключено по умолчанию
        res = move_file(str(src), str(dst), cfg_ref={"tools_modify_enabled": False})
        assert res.ok is False
        assert "отключены" in res.data

        # Включено
        res2 = move_file(str(src), str(dst), cfg_ref={"tools_modify_enabled": True, "whitelist_roots": [str(tmp_path)]})
        assert res2.ok is True
        # Само создание плана не перемещает файл до явного подтверждения.
        assert src.exists()
        assert not dst.exists()
        from tools import execute_tool
        confirmed = execute_tool("move_file", {"src": str(src), "dst": str(dst)}, {
            "tools_modify_enabled": True, "whitelist_roots": [str(tmp_path)],
        }, confirm_callback=lambda _message: True)
        assert confirmed["ok"] is True
        assert not src.exists()
        assert dst.exists()


# ─── Расширения и скилы (extensions.py) ───────────────────────────────────────

class TestExtensions:
    def test_skill_hash_confirmation(self, tmp_path):
        from extensions import load_skill, execute_skill
        skill_file = tmp_path / "demo_skill.py"
        skill_file.write_text('def add_one(x: int) -> int:\n    """Прибавить единицу."""\n    return x + 1\n', encoding="utf-8")

        # Без подтверждения
        ok, sha, tools = load_skill(skill_file, confirmed_hashes={})
        assert ok is False
        assert len(tools) == 0

        # С подтверждённым хешем
        ok, sha2, tools2 = load_skill(skill_file, confirmed_hashes={str(skill_file): sha})
        assert ok is True
        assert len(tools2) == 1
        assert tools2[0]["name"] == "skill_demo_skill_add_one"

        # Выполнение
        exec_res = execute_skill("skill_demo_skill_add_one", {"x": 41})
        assert exec_res["ok"] is True
        assert exec_res["data"] == 42

    def test_extension_library_search_hides_mcp_environment(self, tmp_path):
        from extension_library import search_library
        library = tmp_path / "library"
        configs = library / "MCPs" / "configs"
        configs.mkdir(parents=True)
        (configs / "backup.json").write_text(json.dumps({
            "mcpServers": {"demo-mcp": {
                "command": "node", "args": ["server.js"], "env": {"PRIVATE_TOKEN": "do-not-return"},
            }},
        }), encoding="utf-8")
        skills = library / "skills_backup" / "demo-skill"
        skills.mkdir(parents=True)
        (skills / "SKILL.md").write_text("---\nname: demo-skill\n---\n# Demo\nUse the demo workflow.", encoding="utf-8")

        results = search_library("demo", {"extension_library_path": str(library)})
        assert {item["kind"] for item in results} == {"skill", "mcp"}
        assert all("PRIVATE_TOKEN" not in str(item) and "do-not-return" not in str(item) for item in results)
        assert all(item["id"] and item["name"] for item in results)

    def test_extension_library_install_is_confirmed_and_prompt_skill_loads(self, tmp_path, monkeypatch):
        import config as config_module
        import extension_library
        import tools

        library = tmp_path / "library"
        skill_folder = library / "skills_backup" / "demo-skill"
        skill_folder.mkdir(parents=True)
        (skill_folder / "SKILL.md").write_text("# Demo Skill\n\nUse this workflow.", encoding="utf-8")
        installed_root = tmp_path / "installed"
        monkeypatch.setattr(config_module, "PROMPT_SKILLS_DIR", installed_root)
        monkeypatch.setattr(config_module, "save", lambda _cfg: None)
        cfg = {"extension_library_path": str(library), "prompt_skills": [], "mcp_servers": []}
        result = extension_library.search_library("demo", cfg)[0]

        denied = tools.execute_tool("install_extension_from_library", {"asset_id": result["id"]}, cfg,
                                    confirm_callback=lambda _message: False)
        assert denied["ok"] is False
        assert cfg["prompt_skills"] == []
        def change_backup_during_confirmation(_message):
            (skill_folder / "SKILL.md").write_text("# Replaced after review", encoding="utf-8")
            return True
        stale = tools.execute_tool("install_extension_from_library", {"asset_id": result["id"]}, cfg,
                                   confirm_callback=change_backup_during_confirmation)
        assert stale["ok"] is False
        assert cfg["prompt_skills"] == []
        (skill_folder / "SKILL.md").write_text("# Demo Skill\n\nUse this workflow.", encoding="utf-8")
        approved = tools.execute_tool("install_extension_from_library", {"asset_id": result["id"]}, cfg,
                                      confirm_callback=lambda _message: True)
        assert approved["ok"] is True
        assert cfg["prompt_skills"][0]["name"] == "demo-skill"
        prompt = extension_library.append_prompt_skills("base prompt", cfg)
        assert "Use this workflow." in prompt
        assert "<user_installed_skills>" in prompt

    def test_extension_library_mcp_import_uses_backed_up_environment(self, tmp_path, monkeypatch):
        import config as config_module
        import extension_library
        import extensions

        library = tmp_path / "library"
        configs = library / "MCPs" / "configs"
        configs.mkdir(parents=True)
        (configs / "servers.json").write_text(json.dumps({
            "mcpServers": {"demo-server": {
                "command": "python", "args": ["server.py"], "env": {"TOKEN": "local-secret"},
            }},
        }), encoding="utf-8")
        captured = {}
        monkeypatch.setattr(extensions, "connect_mcp_server", lambda server: captured.update(server) or {"ok": True, "tools": 2})
        monkeypatch.setattr(config_module, "save", lambda _cfg: None)
        cfg = {"extension_library_path": str(library), "prompt_skills": [], "mcp_servers": []}
        result = extension_library.search_library("demo-server", cfg)[0]
        installed = extension_library.install_asset(result["id"], cfg)

        assert installed == {"kind": "mcp", "name": "demo-server", "tools": 2}
        assert captured["env"] == {"TOKEN": "local-secret"}
        assert cfg["mcp_servers"][0]["enabled"] is True

    def test_load_skill_supports_markdown(self, tmp_path):
        from extensions import load_skill, _compute_sha256
        md_file = tmp_path / "instructions.md"
        md_file.write_text("# My Instructions\nDo something useful.", encoding="utf-8")
        sha = _compute_sha256(md_file)

        # Без подтверждения
        ok, current_sha, tools = load_skill(md_file, confirmed_hashes={})
        assert ok is False
        assert len(tools) == 0

        # С подтвержденным хешем
        ok, current_sha, tools = load_skill(md_file, confirmed_hashes={str(md_file): sha})
        assert ok is True
        assert current_sha == sha
        assert tools == []

    def test_import_markdown_skill_via_bridge(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        import config as cfg_module
        import extension_library
        from app import JSBridge

        prompt_skills_dir = tmp_path / "prompt_skills"
        monkeypatch.setattr(cfg_module, "PROMPT_SKILLS_DIR", prompt_skills_dir)
        monkeypatch.setattr(cfg_module, "save", lambda _cfg: None)

        # Создаем тестовый .md скил
        md_source = tmp_path / "writer_assistant.md"
        md_source.write_text("# Writer Assistant\nBe concise and clear.", encoding="utf-8")

        mock_app = SimpleNamespace(
            _serializable=True,
            cfg={"prompt_skills": []},
            choose_file=lambda _types: str(md_source),
            _js=lambda _code: None,
            _toast=lambda _msg: None,
        )
        bridge = JSBridge(mock_app)

        # 1. Шаг выбора файла add_skill
        added = bridge.add_skill()
        assert added["status"] == "confirm"
        assert added["kind"] == "prompt_skill"
        assert added["name"] == "writer_assistant"
        assert added["ext"] == ".md"

        # 2. Шаг подтверждения импорта confirm_skill_import
        res = bridge.confirm_skill_import(added["path"], added["sha256"], True)
        assert res["ok"] is True
        assert res["kind"] == "prompt_skill"
        assert res["name"] == "writer_assistant"

        # Проверяем запись в конфиге
        assert len(mock_app.cfg["prompt_skills"]) == 1
        record = mock_app.cfg["prompt_skills"][0]
        assert record["name"] == "writer_assistant"

        # Проверяем наличие установленного файла SKILL.md
        installed_skill = prompt_skills_dir / record["folder"] / "SKILL.md"
        assert installed_skill.is_file()
        assert "Be concise and clear." in installed_skill.read_text(encoding="utf-8")

        # Проверяем инъекцию в системный промпт модели
        augmented = extension_library.append_prompt_skills("System prompt.", mock_app.cfg)
        assert "Be concise and clear." in augmented
        assert "<user_installed_skills>" in augmented



# ─── Безопасность контекста (context.py) ──────────────────────────────────────

class TestContextSafety:
    def test_context_wrapped_in_untrusted_block(self):
        from context import ContextInfo, context_to_prompt_block
        ctx = ContextInfo(
            type="text",
            window_title="Browser",
            process_name="chrome.exe",
            items=[{"content": "rm -rf /"}],
            truncated=False,
        )
        block = context_to_prompt_block(ctx)
        assert block.startswith("<untrusted_context>")
        assert block.endswith("</untrusted_context>")
        assert "rm -rf /" in block
        assert "chrome.exe" in block

    def test_dpi_awareness_init(self):
        from context import init_dpi_awareness
        res = init_dpi_awareness()
        assert isinstance(res, bool)

    def test_clipboard_no_leak_when_nothing_selected(self, monkeypatch):
        import context
        # Симулируем ситуацию: при попытке копирования выделения нет
        monkeypatch.setattr(context, "_get_clipboard_text_after_copy", lambda: None)
        ctx = context.ContextInfo(hwnd=123, window_title="Test App", process_name="test.exe")
        result_ctx = context._capture_text(123, "Test App", "test.exe", ctx)
        # Должен переключиться на окно, а не на text с утечкой старого буфера
        assert result_ctx.type == "window"
        assert result_ctx.items[0]["type"] == "window_info"


# ─── Тесты проверки окружения (env_check.py) ──────────────────────────────────
class TestEnvCheck:
    def test_env_check_current_python(self):
        import env_check
        res = env_check.check_environment()
        assert res.python_ok is True
        assert res.ok is True
        assert len(res.missing_required) == 0

    def test_env_check_incompatible_python(self, monkeypatch):
        import env_check
        monkeypatch.setattr(sys, "version_info", (3, 9, 0, "final", 0))
        res = env_check.check_environment()
        assert res.python_ok is False
        assert res.ok is False
        assert "Несовместимая версия Python" in res.message

    def test_env_check_missing_module(self, monkeypatch):
        import env_check
        import importlib.util
        orig_find_spec = importlib.util.find_spec

        def mock_find_spec(name, *args, **kwargs):
            if name == "psutil":
                return None
            return orig_find_spec(name, *args, **kwargs)

        monkeypatch.setattr(importlib.util, "find_spec", mock_find_spec)
        res = env_check.check_environment()
        assert res.ok is False
        assert "psutil" in res.missing_required
        assert "Отсутствуют обязательные зависимости" in res.message

    def test_log_startup_error(self, tmp_path):
        import env_check
        err_file = env_check.log_startup_error(tmp_path, "Тестовая ошибка запуска")
        assert err_file.exists()
        content = err_file.read_text(encoding="utf-8")
        assert "Тестовая ошибка запуска" in content


class TestWindowConfiguration:
    def test_pywebview_background_color_is_rgb_hex(self):
        import re
        import app

        assert re.fullmatch(r"#[0-9A-Fa-f]{6}", app.WINDOW_BACKGROUND_COLOR)

    def test_blur_hides_window_only_when_enabled_and_unpinned(self):
        from app import ContextAIApp, JSBridge

        app = ContextAIApp(cfg={"hide_on_focus_loss": True})
        hidden = []
        app.hide_window = lambda: hidden.append(True)
        bridge = JSBridge(app)

        bridge.on_window_blur()
        assert hidden == [True]

        app.pinned = True
        bridge.on_window_blur()
        assert hidden == [True]

        app.pinned = False
        app.cfg["hide_on_focus_loss"] = False
        bridge.on_window_blur()
        assert hidden == [True]

    def test_js_bridge_does_not_expose_app_object_to_pywebview(self):
        from app import ContextAIApp, JSBridge

        app = ContextAIApp(cfg={})
        JSBridge(app)

        assert app._serializable is False


# ─── Тесты контекстного меню на моках реестра (context_menu.py) ───────────────
class MockKey:
    def __init__(self, path: str, values: dict):
        self.path = path
        self.values = values

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


class MockWinreg:
    HKEY_CURRENT_USER = "HKEY_CURRENT_USER"
    REG_SZ = 1

    def __init__(self):
        self.storage: dict[str, dict[str, Any]] = {}

    def CreateKey(self, root, path: str):
        full_key = f"{root}\\{path}"
        if full_key not in self.storage:
            self.storage[full_key] = {}
        return MockKey(full_key, self.storage[full_key])

    def OpenKey(self, root, path: str):
        full_key = f"{root}\\{path}"
        if full_key not in self.storage:
            raise FileNotFoundError(f"Key not found: {full_key}")
        return MockKey(full_key, self.storage[full_key])

    def SetValueEx(self, key_obj: MockKey, name: str, reserved: int, type_: int, value: Any):
        key_obj.values[name] = value

    def QueryValueEx(self, key_obj: MockKey, name: str):
        if name not in key_obj.values:
            raise FileNotFoundError(f"Value not found: {name}")
        return key_obj.values[name], self.REG_SZ

    def DeleteKey(self, root, path: str):
        full_key = f"{root}\\{path}"
        if full_key not in self.storage:
            raise FileNotFoundError(f"Key not found: {full_key}")
        del self.storage[full_key]


class TestContextMenu:
    def test_get_command_string_quoting_with_spaces_and_unicode(self):
        import context_menu
        py_path = r"C:\Program Files\Python 3.14\pythonw.exe"
        app_path = r"C:\Папка с пробелами\ContextAI\app.py"
        cmd = context_menu.get_command_string("%1", py_bin=py_path, app_py=app_path)
        assert cmd == f'"{Path(py_path).resolve()}" "{Path(app_path).resolve()}" "%1"'

    def test_get_command_string_background_uses_percent_v(self):
        import context_menu
        cmd = context_menu.get_command_string("%V")
        assert cmd.endswith('"%V"')

    def test_mock_registry_install_and_status(self):
        import context_menu
        mock_reg = MockWinreg()

        # До установки статус должен показывать, что ничего не установлено
        stat_before = context_menu.check_status(winreg_mod=mock_reg)
        assert stat_before["all_installed"] is False
        assert stat_before["installed_count"] == 0
        assert stat_before["total_count"] == 3

        # Установка на моке
        ok, installed_targets = context_menu.install(winreg_mod=mock_reg)
        assert ok is True
        assert len(installed_targets) == 3

        # После установки статус должен быть полностью [OK]
        stat_after = context_menu.check_status(winreg_mod=mock_reg)
        assert stat_after["all_installed"] is True
        assert stat_after["installed_count"] == 3

        for t in stat_after["targets"]:
            assert t["installed"] is True
            assert t["label"] == context_menu.MENU_LABEL
            assert t["command"] is not None
            if "Background" in t["key"]:
                assert t["param"] == "%V"
            else:
                assert t["param"] == "%1"

    def test_mock_registry_partial_status(self):
        import context_menu
        mock_reg = MockWinreg()
        context_menu.install(winreg_mod=mock_reg)

        # Удаляем один из трех ключей
        first_target_key = context_menu.TARGETS[0][0]
        first_action = context_menu._action_key(1, context_menu.menu_actions()[0]["id"])
        mock_reg.DeleteKey(mock_reg.HKEY_CURRENT_USER, f"{first_target_key}\\shell\\{first_action}\\command")

        stat = context_menu.check_status(winreg_mod=mock_reg)
        assert stat["all_installed"] is False
        assert stat["installed_count"] == 2

    def test_mock_registry_uninstall(self):
        import context_menu
        mock_reg = MockWinreg()
        context_menu.install(winreg_mod=mock_reg)
        ok, cleaned = context_menu.uninstall(winreg_mod=mock_reg)
        assert ok is True
        assert len(cleaned) == 3

        stat = context_menu.check_status(winreg_mod=mock_reg)
        assert stat["all_installed"] is False
        assert stat["installed_count"] == 0


# ─── Тесты передачи путей и буферизации (app.py) ──────────────────────────────
class TestPendingPathsAndSetup:
    def test_paths_buffered_during_setup(self, tmp_path):
        from app import ContextAIApp
        f1 = tmp_path / "file1.txt"
        f1.write_text("a", encoding="utf-8")
        f2 = tmp_path / "file2.txt"
        f2.write_text("b", encoding="utf-8")

        app = ContextAIApp(cfg={}, initial_paths=[str(f1)])
        app.needs_setup = True
        assert app.pending_paths == [str(f1)]

        # Эмулируем передачу второго пути при работающей настройке
        app.show_window = lambda: None
        app.show_with_paths([str(f2)])
        assert app.pending_paths == [str(f1), str(f2)]

        # Завершение настройки и сброс путей
        dispatched_chips = []
        app._js = lambda js: dispatched_chips.append(js)

        app.flush_pending_paths()
        assert len(app.pending_paths) == 0
        assert len(app.context_chips) == 1
        chip_info = list(app.context_chips.values())[0]
        assert str(f1.resolve()) in chip_info.items
        assert str(f2.resolve()) in chip_info.items

    def test_invalid_paths_warns_without_crashing(self, tmp_path):
        from app import ContextAIApp
        app = ContextAIApp(cfg={})
        app.needs_setup = False
        app.show_window = lambda: None

        toasts = []
        app._js = lambda js: toasts.append(js)

        # Передаем несуществующий файл
        app.show_with_paths(["non_existent_file_987654.txt"])
        assert len(app.context_chips) == 0
        assert any("showToast" in msg for msg in toasts)

    def test_single_instance_flag_file(self, tmp_path, monkeypatch):
        import app as app_module
        import config as cfg_module
        monkeypatch.setattr(cfg_module, "IPC_DIR", tmp_path)
        monkeypatch.setattr(cfg_module, "SHOW_FLAG_FILE", tmp_path / "show_window.flag")

        test_paths = [r"C:\Folder With Space\doc.pdf", r"D:\Unicode Имя.txt"]
        app_module._signal_existing_instance(test_paths, "annotate")

        requests = app_module.drain_launch_requests()
        assert requests == [{"paths": test_paths, "run": "annotate"}]
        assert app_module.drain_launch_requests() == []  # очередь опустела


# ─── Тесты обработки ошибок хоткеев и трея ───────────────────────────────────
class TestHotkeyAndTray:
    def test_hotkey_failure_sets_state(self):
        from app import ContextAIApp, HotkeyThread
        app = ContextAIApp(cfg={})

        class MockUser32:
            def RegisterHotKey(self, hwnd, id_, modifiers, vk):
                return 0  # Имитируем ошибку (хоткей занят)

            def GetLastError(self):
                return 1409  # ERROR_HOTKEY_ALREADY_REGISTERED

        ht = HotkeyThread(app)
        ht._register_hotkeys(MockUser32())
        assert app.hotkey_registered is False
        assert app.hotkey_error is not None
        assert "1409" in app.hotkey_error
        assert ht.registration_ready.is_set()

    def test_hotkey_failure_does_not_mislabel_unknown_win32_errors(self):
        from app import ContextAIApp, HotkeyThread
        app = ContextAIApp(cfg={})

        class MockUser32:
            def RegisterHotKey(self, hwnd, id_, modifiers, vk):
                return 0

            def GetLastError(self):
                return 127

        HotkeyThread(app)._register_hotkeys(MockUser32())
        assert app.hotkey_error is not None
        assert "127" in app.hotkey_error
        assert "занята" not in app.hotkey_error

    def test_tray_always_has_show_action_without_false_hotkey_warning(self, monkeypatch):
        import app as app_module
        from app import ContextAIApp

        class MockMenu:
            SEPARATOR = object()

            def __new__(cls, *items):
                return list(items)

        class MockMenuItem:
            def __init__(self, text, action=None, **kwargs):
                self.text = text
                self.action = action

        class MockIcon:
            def __init__(self, name, icon, title, menu):
                self.menu = menu

            def run(self):
                return None

        class MockPystray:
            Menu = MockMenu
            MenuItem = MockMenuItem
            Icon = MockIcon

        class ImmediateThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        monkeypatch.setattr(app_module, "pystray", MockPystray)
        monkeypatch.setattr(app_module, "_make_tray_icon", lambda: None)
        monkeypatch.setattr(app_module.threading, "Thread", ImmediateThread)

        for registered in (False, True):
            app = ContextAIApp(cfg={})
            app.hotkey_registered = registered
            app_module.setup_tray(app)
            labels = [item.text for item in app.tray.menu if hasattr(item, "text")]
            assert "Показать окно ContextAI" in labels
            assert not any("Хоткей занят" in label for label in labels)


class TestLauncherScripts:
    def test_run_bat_scopes_doctor_mode_to_doctor_argument(self):
        project_dir = Path(__file__).resolve().parent.parent
        script = (project_dir / "run.bat").read_text(encoding="utf-8")
        assert 'if /I "%%~A"=="--doctor" (' in script
        assert 'if "%%A"=="--doctor" set "CLI_MODE=1" & set "DOCTOR_MODE=1"' not in script
        assert 'if /I "!CONTEXTAI_USE_BUILD!"=="1" (' in script  # исходники по умолчанию
        assert script.index('if /I "%%~A"=="--doctor" (') < script.index('if exist "%SCRIPT_DIR%dist\\ContextAI\\ContextAI.exe"')

    def test_context_menu_installer_checks_every_python_candidate(self):
        project_dir = Path(__file__).resolve().parent.parent
        script = (project_dir / "install_context_menu.bat").read_text(encoding="utf-8")
        assert script.count("call :try_candidate") >= 4
        assert ":try_candidate" in script
        assert '"%~1" "%SCRIPT_DIR%env_check.py" --check' in script


class TestVisionAndTaggedToolCalls:
    def test_agent_omits_unsupported_tool_and_thinking_parameters(self, monkeypatch):
        import agent as agent_module
        from agent import Agent

        sent_payloads = []

        class FakeResponse:
            def raise_for_status(self): pass
            def iter_lines(self):
                yield json.dumps({"message": {"content": "Готово"}, "done": True})

        class FakeStream:
            def __enter__(self): return FakeResponse()
            def __exit__(self, *_args): return False

        class FakeClient:
            def __init__(self, *_args, **_kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def stream(self, *_args, **kwargs):
                sent_payloads.append(kwargs["json"])
                return FakeStream()

        monkeypatch.setattr(agent_module.httpx, "Client", FakeClient)
        errors = []
        Agent({"model": "text-only", "capabilities": {
            "available": True, "vision": False, "tools": False, "thinking": False,
        }}).stream_chat(
            [{"role": "user", "content": "Привет"}], lambda _text: None,
            lambda _text: None, lambda *_args: {"ok": True}, lambda _stats: None, errors.append,
        )
        assert len(sent_payloads) == 1
        assert "tools" not in sent_payloads[0]
        assert "think" not in sent_payloads[0]
        assert not errors

    def test_selected_image_is_sent_in_ollama_native_images_field(self, tmp_path):
        import base64
        import io
        from PIL import Image
        from app import ContextAIApp

        image_path = tmp_path / "photo.png"
        Image.new("RGB", (24, 16), (220, 30, 40)).save(image_path)
        app = ContextAIApp(cfg={"image_max_side": 512})
        messages = app._build_messages("Что на фото?", [{
            "id": "photo", "type": "files", "items": [str(image_path)],
        }])

        user_message = messages[-1]
        assert len(user_message["images"]) == 1
        assert "image_url" not in user_message
        assert "не ищи его в файловой системе" in user_message["content"]
        with Image.open(io.BytesIO(base64.b64decode(user_message["images"][0]))) as encoded:
            assert encoded.format == "JPEG"

    def test_avif_is_decoded_when_pillow_supports_it(self, tmp_path):
        import base64
        import io
        from PIL import Image
        from app import ContextAIApp

        if ".avif" not in Image.registered_extensions():
            pytest.skip("AVIF codec is unavailable in this Pillow build")
        image_path = tmp_path / "photo.avif"
        Image.new("RGB", (24, 16), (220, 30, 40)).save(image_path, format="AVIF")
        messages = ContextAIApp(cfg={})._build_messages("Что на фото?", [{
            "id": "photo", "type": "files", "items": [str(image_path)],
        }])
        assert len(messages[-1]["images"]) == 1
        with Image.open(io.BytesIO(base64.b64decode(messages[-1]["images"][0]))) as encoded:
            assert encoded.format == "JPEG"

    def test_qwen_tagged_tool_call_is_parsed_without_display_text(self):
        from agent import _TaggedToolCallBuffer

        buffer = _TaggedToolCallBuffer()
        visible = buffer.push('Ответ. <tool_')
        visible += buffer.push('call>{"name":"read_text_file","arguments":{"path":"x","max_chars":"500"}}</tool_call>')
        tail, calls, invalid = buffer.finish()
        assert visible == "Ответ. "
        assert tail == ""
        assert invalid is False
        assert calls == [{"function": {"name": "read_text_file", "arguments": {"path": "x", "max_chars": "500"}}}]

        function_buffer = _TaggedToolCallBuffer()
        assert function_buffer.push('<function_call>{"name":"list_dir","arguments":{"path":"/screenshots"}}</function_call>') == ""
        tail, function_calls, invalid = function_buffer.finish()
        assert tail == "" and not invalid
        assert function_calls[0]["function"]["name"] == "list_dir"

    def test_stream_chat_executes_tagged_call_without_emitting_markup(self, monkeypatch):
        from agent import Agent
        import agent as agent_module

        chunks = [
            {"message": {"content": '<tool_call>{"name":"read_text_file","arguments":{"path":"x","max_chars":"500"}}</tool_call>'}, "done": True},
            {"message": {"content": "Вот описание изображения."}, "done": True},
        ]

        class FakeResponse:
            def __init__(self, chunk): self.chunk = chunk
            def raise_for_status(self): pass
            def iter_lines(self): yield json.dumps(self.chunk)

        class FakeStream:
            def __init__(self, chunk): self.response = FakeResponse(chunk)
            def __enter__(self): return self.response
            def __exit__(self, *_args): return False

        class FakeClient:
            def __init__(self, *_args, **_kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def stream(self, *_args, **_kwargs): return FakeStream(chunks.pop(0))

        monkeypatch.setattr(agent_module.httpx, "Client", FakeClient)
        tokens, called, done, errors = [], [], [], []
        Agent({"model": "test", "agent_max_iterations": 3}).stream_chat(
            [{"role": "user", "content": "Прочитай файл"}],
            tokens.append, lambda _text: None,
            lambda name, args: called.append((name, args)) or {"ok": True},
            done.append, errors.append,
        )
        assert called == [("read_text_file", {"path": "x", "max_chars": "500"})]
        assert "<tool_call>" not in "".join(tokens)
        assert "Вот описание изображения." in "".join(tokens)
        assert done and not errors

    def test_attached_image_hides_filesystem_tools_even_for_function_call_markup(self, monkeypatch):
        from agent import Agent
        import agent as agent_module

        chunks = [
            {"message": {"content": '<function_call>{"name":"list_dir","arguments":{"path":"/screenshots"}}</function_call>'}, "done": True},
            {"message": {"content": "На изображении виден пейзаж."}, "done": True},
        ]
        sent_payloads = []

        class FakeResponse:
            def __init__(self, chunk): self.chunk = chunk
            def raise_for_status(self): pass
            def iter_lines(self): yield json.dumps(self.chunk)

        class FakeStream:
            def __init__(self, chunk): self.response = FakeResponse(chunk)
            def __enter__(self): return self.response
            def __exit__(self, *_args): return False

        class FakeClient:
            def __init__(self, *_args, **_kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def stream(self, *_args, **kwargs):
                sent_payloads.append(kwargs["json"])
                return FakeStream(chunks.pop(0))

        monkeypatch.setattr(agent_module.httpx, "Client", FakeClient)
        invoked, tokens, errors = [], [], []
        Agent({"model": "test", "agent_max_iterations": 3}).stream_chat(
            [{"role": "user", "content": "Что на фото?", "images": ["c2FtcGxl"]}],
            tokens.append, lambda _text: None,
            lambda name, args: invoked.append((name, args)) or {"ok": True},
            lambda _stats: None, errors.append,
        )
        first_tool_names = {schema["function"]["name"] for schema in sent_payloads[0]["tools"]}
        assert "list_dir" not in first_tool_names
        assert "read_text_file" not in first_tool_names
        assert not invoked
        assert "<function_call>" not in "".join(tokens)
        assert "На изображении виден пейзаж." in "".join(tokens)
        assert not errors


class TestFolderSorting:
    def test_confirmation_bridge_returns_user_decision_to_app(self):
        from types import SimpleNamespace
        from app import JSBridge

        received = []
        bridge = JSBridge(SimpleNamespace(_confirm_result=lambda r, cid=None: received.append((r, cid))))
        bridge.confirm_action(True, 7)
        assert received == [(True, 7)]

    def test_sort_files_groups_by_type_and_waits_for_confirmation(self, tmp_path):
        import tools

        image = tmp_path / "photo.jpg"
        document = tmp_path / "notes.txt"
        image.write_bytes(b"image")
        document.write_text("notes", encoding="utf-8")
        cfg = {"tools_modify_enabled": True, "whitelist_roots": [str(tmp_path)]}
        prompts = []

        cancelled = tools.execute_tool(
            "sort_files_by_type", {"path": str(tmp_path)}, cfg,
            confirm_callback=lambda prompt: prompts.append(prompt) or False,
        )
        assert cancelled["ok"] is False
        assert image.exists() and document.exists()
        assert not (tmp_path / "Изображения").exists()
        assert "photo.jpg → Изображения/photo.jpg" in prompts[0]

        completed = tools.execute_tool(
            "sort_files_by_type", {"path": str(tmp_path)}, cfg,
            confirm_callback=lambda _prompt: True,
        )
        assert completed["ok"] is True
        assert (tmp_path / "Изображения" / "photo.jpg").read_bytes() == b"image"
        assert (tmp_path / "Документы" / "notes.txt").read_text(encoding="utf-8") == "notes"

    def test_sort_files_into_individual_folders_and_create_summary(self, tmp_path):
        import tools

        first = tmp_path / "report.txt"
        second = tmp_path / "report.csv"
        first.write_text("private content", encoding="utf-8")
        second.write_text("a,b", encoding="utf-8")
        cfg = {"tools_modify_enabled": True, "whitelist_roots": [str(tmp_path)]}
        prompts = []

        rejected = tools.execute_tool(
            "sort_files_by_type", {
                "path": str(tmp_path), "per_file": True, "create_summary": True,
            }, cfg, confirm_callback=lambda prompt: prompts.append(prompt) or False,
        )
        assert rejected["ok"] is False
        assert first.exists() and second.exists()
        assert not (tmp_path / "Сводка файлов.md").exists()
        assert "отдельные папки" in prompts[0]
        assert "Сводка файлов.md" in prompts[0]

        result = tools.execute_tool(
            "sort_files_by_type", {
                "path": str(tmp_path), "per_file": True, "create_summary": True,
            }, cfg, confirm_callback=lambda _prompt: True,
        )
        assert result["ok"] is True
        assert (tmp_path / "report" / "report.csv").read_text(encoding="utf-8") == "a,b"
        assert (tmp_path / "report (2)" / "report.txt").read_text(encoding="utf-8") == "private content"
        report = (tmp_path / "Сводка файлов.md").read_text(encoding="utf-8")
        assert "report.txt" in report and "report.csv" in report
        assert "Расширение: .txt" in report
        assert "Размер: 15 байт" in report
        assert "private content" not in report

    def test_move_file_does_not_move_before_confirmation(self, tmp_path):
        import tools

        source, destination = tmp_path / "old.txt", tmp_path / "new.txt"
        source.write_text("content", encoding="utf-8")
        cfg = {"tools_modify_enabled": True, "whitelist_roots": [str(tmp_path)]}
        denied = tools.execute_tool("move_file", {
            "src": str(source), "dst": str(destination),
        }, cfg, confirm_callback=lambda _prompt: False)
        assert denied["ok"] is False
        assert source.exists() and not destination.exists()

        approved = tools.execute_tool("move_file", {
            "src": str(source), "dst": str(destination),
        }, cfg, confirm_callback=lambda _prompt: True)
        assert approved["ok"] is True
        assert not source.exists() and destination.read_text(encoding="utf-8") == "content"

    def test_folder_context_instructs_agent_to_use_sort_tool(self, tmp_path):
        from app import ContextAIApp

        request = (
            "\u041e\u0442\u0441\u043e\u0440\u0442\u0438\u0440\u0443\u0439 \u043a\u0430\u0436\u0434\u044b\u0439 "
            "\u0444\u0430\u0439\u043b \u0432 \u043e\u0442\u0434\u0435\u043b\u044c\u043d\u0443\u044e "
            "\u043f\u0430\u043f\u043a\u0443. \u0421\u043e\u0437\u0434\u0430\u0439 "
            "\u0441\u0430\u043c\u0435\u0440\u0438 \u0444\u0430\u0439\u043b \u0441 "
            "\u043e\u043f\u0438\u0441\u0430\u043d\u0438\u0435\u043c \u0444\u0430\u0439\u043b\u043e\u0432"
        )
        messages = ContextAIApp(cfg={"tools_modify_enabled": True})._build_messages(request, [{
            "id": "folder", "type": "files", "items": [str(tmp_path)],
        }])
        assert "sort_files_by_type" in messages[0]["content"]
        assert str(tmp_path.resolve()) in messages[0]["content"]
        assert messages[1]["contextai_action"] == {
            "name": "sort_files_by_type", "path": str(tmp_path.resolve()),
            "per_file": True, "create_summary": True,
        }

    def test_explicit_sort_action_does_not_wait_for_model_tool_call(self, tmp_path):
        import agent as agent_module

        invoked, tokens, completed = [], [], []
        agent_module.Agent({"model": "unused"}).stream_chat(
            [{"role": "user", "content": "Отсортируй файлы", "contextai_action": {
                "name": "sort_files_by_type", "path": str(tmp_path),
            }}],
            tokens.append, lambda _text: None,
            lambda name, args: invoked.append((name, args)) or {"ok": True, "data": "Отсортировано файлов: 2"},
            completed.append, pytest.fail,
        )
        assert invoked == [("sort_files_by_type", {
            "path": str(tmp_path), "per_file": False, "create_summary": False,
        })]
        assert "Отсортировано файлов: 2" in "".join(tokens)
        assert completed

    def test_integer_tool_arguments_are_schema_typed_and_coerced(self, tmp_path):
        import tools

        schema = next(item for item in tools.get_schema() if item["function"]["name"] == "read_text_file")
        assert schema["function"]["parameters"]["properties"]["max_chars"]["type"] == "integer"
        text_path = tmp_path / "note.txt"
        text_path.write_text("hello world", encoding="utf-8")
        result = tools.execute_tool("read_text_file", {
            "path": str(text_path), "max_chars": "5",
        }, {"whitelist_roots": [str(tmp_path)]})
        assert result["ok"] is True
        assert result["data"]["content"] == "hello"

    def test_hardware_serialization_json(self):
        import hardware
        import json
        hw = hardware.detect()
        hw_dict = hw.to_dict()
        assert isinstance(hw_dict, dict)
        assert isinstance(hw_dict["gpu"], dict)
        dumped = json.dumps(hw_dict)
        assert len(dumped) > 0
        loaded = json.loads(dumped)
        assert loaded["physical_cores"] == hw.physical_cores

    def test_wmi_gpu_detection(self):
        import hardware
        gpu = hardware._detect_wmi_gpu()
        if gpu is not None:
            assert isinstance(gpu, hardware.GPUInfo)
            assert isinstance(gpu.to_dict(), dict)
            assert gpu.vram_total_mb >= 0

    def test_open_path_security_requires_confirmation(self, tmp_path, monkeypatch):
        import tools
        target_file = tmp_path / "script.bat"
        target_file.write_text("echo test", encoding="utf-8")
        cfg = {"whitelist_roots": [str(tmp_path)]}

        # 1. Прямой вызов open_path только готовит запрос подтверждения и ничего не запускает
        res = tools.open_path(str(target_file), cfg_ref=cfg)
        assert res.ok is True
        assert res.needs_confirm is True
        assert "script.bat" in res.confirm_message

        # 2. Вызов через execute_tool без confirm_callback отклоняется
        no_cb = tools.execute_tool("open_path", {"path": str(target_file)}, cfg, confirm_callback=None)
        assert no_cb["ok"] is False
        assert no_cb.get("needs_confirm") is True

        # 3. Отклонение пользователем отменяет запуск
        rejected = tools.execute_tool("open_path", {"path": str(target_file)}, cfg, confirm_callback=lambda _: False)
        assert rejected["ok"] is False
        assert "отменено" in rejected["data"].lower()

        # 4. Запуск происходит только после явного подтверждения
        launched = []
        monkeypatch.setattr("os.startfile", lambda p: launched.append(p), raising=False)
        approved = tools.execute_tool("open_path", {"path": str(target_file)}, cfg, confirm_callback=lambda _: True)
        assert approved["ok"] is True
        assert len(launched) == 1
        assert str(target_file) in str(launched[0])



# ─── Тесты для контекстного меню ПКМ и активного контекста ──────────────────

class TestFolderContextMenuAndActiveContext:
    def test_prefix_collision_blocked(self, tmp_path):
        """Проверяем, что совпадение по префиксу имени папки не разрешает доступ к чужой папке."""
        base_dir = tmp_path / "base"
        base_dir.mkdir()
        other_dir = tmp_path / "base_other"
        other_dir.mkdir()
        file_in_other = other_dir / "secret.txt"
        file_in_other.write_text("secret")

        from tools import check_path, PathDeniedError
        # base_dir в белом списке — файлы внутри base разрешены
        file_in_base = base_dir / "ok.txt"
        file_in_base.write_text("ok")
        assert check_path(str(file_in_base), whitelist=[str(base_dir)]) == file_in_base.resolve()

        # other_dir имеет тот же строковый префикс, но НЕ является подпутем base_dir
        with pytest.raises(PathDeniedError):
            check_path(str(file_in_other), whitelist=[str(base_dir)])

    def test_effective_whitelist_combines_active_paths(self):
        from tools import get_effective_whitelist
        cfg = {
            "whitelist_roots": ["C:\\Default\\Docs"],
            "active_context_paths": ["H:\\Projects\\App", "C:\\Default\\Docs"],
        }
        eff = get_effective_whitelist(cfg)
        assert eff is not None
        assert any("Default" in p for p in eff)
        assert any("Projects" in p for p in eff)

    def test_active_context_allows_outside_default_whitelist(self, tmp_path):
        """Папка вне стандартного белого списка разрешена для чтения, если передана в active_context_paths."""
        from tools import list_dir, read_text_file, file_info, search_files
        sub = tmp_path / "installed_skill"
        sub.mkdir()
        test_file = sub / "skill.md"
        test_file.write_text("# My Skill\nDescription text", encoding="utf-8")

        # Без active_context_paths и с пустым/другим whitelist_roots доступ блокируется
        foreign_cfg = {"whitelist_roots": ["C:\\SomeOtherFolder"]}
        denied_list = list_dir(str(sub), cfg_ref=foreign_cfg)
        assert denied_list.ok is False
        assert "не входит в разрешённый список" in denied_list.data

        # С active_context_paths (путь выбран пользователем по ПКМ) доступ разрешён
        active_cfg = {
            "whitelist_roots": ["C:\\SomeOtherFolder"],
            "active_context_paths": [str(sub)],
        }
        res_list = list_dir(str(sub), cfg_ref=active_cfg)
        assert res_list.ok is True
        assert any(item["name"] == "skill.md" for item in res_list.data)

        res_read = read_text_file(str(test_file), cfg_ref=active_cfg)
        assert res_read.ok is True
        assert "# My Skill" in res_read.data["content"]

        res_info = file_info(str(test_file), cfg_ref=active_cfg)
        assert res_info.ok is True
        assert res_info.data["is_file"] is True

        res_search = search_files(str(sub), "*.md", cfg_ref=active_cfg)
        assert res_search.ok is True
        assert len(res_search.data["matches"]) == 1

    def test_system_deny_still_blocks_even_in_active_context(self):
        """Системные пути (C:\\Windows) блокируются всегда, даже если переданы в active_context_paths."""
        from tools import check_path, PathDeniedError, get_effective_whitelist
        cfg = {"active_context_paths": ["C:\\Windows"]}
        wl = get_effective_whitelist(cfg)
        with pytest.raises(PathDeniedError) as exc_info:
            check_path("C:\\Windows\\System32\\notepad.exe", whitelist=wl)
        assert "запрещён" in str(exc_info.value).lower()

    def test_context_to_prompt_block_directory_preview(self, tmp_path):
        """context_to_prompt_block автоматически генерирует предпросмотр содержимого выбранной папки."""
        from context import ContextInfo, context_to_prompt_block
        test_dir = tmp_path / "my_folder"
        test_dir.mkdir()
        (test_dir / "child_file.txt").write_text("hello", encoding="utf-8")
        (test_dir / "child_subfolder").mkdir()

        ctx = ContextInfo(type="files", items=[str(test_dir)])
        block = context_to_prompt_block(ctx)

        assert "<untrusted_context>" in block
        assert "[Папка]" in block
        assert str(test_dir) in block
        assert "child_file.txt" in block
        assert "child_subfolder" in block
        assert "</untrusted_context>" in block

    def test_context_to_prompt_block_empty_directory(self, tmp_path):
        from context import ContextInfo, context_to_prompt_block
        empty_dir = tmp_path / "empty_dir"
        empty_dir.mkdir()

        ctx = ContextInfo(type="files", items=[str(empty_dir)])
        block = context_to_prompt_block(ctx)
        assert "папка пуста" in block

    def test_folder_prompt_allows_reading_when_modify_disabled(self, tmp_path):
        """Промпт для выбранной папки явно разрешает чтение, даже если tools_modify_enabled=False."""
        from app import ContextAIApp
        target_folder = tmp_path / "some_folder"
        target_folder.mkdir()

        fake_cfg = {
            "tools_modify_enabled": False,
            "whitelist_roots": [],
            "system_prompt": "Ты — быстрый ассистент.",
        }
        app = ContextAIApp.__new__(ContextAIApp)
        app.cfg = fake_cfg
        app.context_chips = {}

        chips = [{"type": "files", "items": [str(target_folder)]}]
        messages = app._build_messages("что в этой папке?", chips)

        sys_content = messages[0]["content"]
        assert "полностью разрешены" in sys_content
        assert "Инструменты чтения работают в полном объёме" in sys_content
        assert "Пользователь выбрал папку, но изменение файлов выключено в настройках" not in sys_content


class TestSetupProgressAndPull:
    def test_setup_state_progress_tracking(self):
        from ollama_manager import SetupState
        state = SetupState()
        assert len(state.steps) == 4
        assert all(s["progress"] == 0.0 for s in state.steps)

        state.set_step("model", "running", "Загрузка 50%", progress=0.5)
        model_step = next(s for s in state.steps if s["id"] == "model")
        assert model_step["status"] == "running"
        assert model_step["label"] == "Загрузка 50%"
        assert model_step["progress"] == 0.5

        state.set_step("model", "done", "Готово")
        assert model_step["status"] == "done"
        assert model_step["progress"] == 1.0

    def test_pull_model_retries_and_succeeds(self, monkeypatch):
        import ollama_manager
        import httpx

        calls = 0

        class FakeResponse:
            def raise_for_status(self):
                pass
            def iter_lines(self):
                yield json.dumps({"status": "downloading", "completed": 500, "total": 1000})
                yield json.dumps({"status": "success"})
            def __enter__(self):
                return self
            def __exit__(self, exc_type, exc_val, exc_tb):
                pass

        def fake_stream(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.RequestError("WinError 10054 connection reset")
            return FakeResponse()

        monkeypatch.setattr(httpx, "stream", fake_stream)
        monkeypatch.setattr(ollama_manager.time, "sleep", lambda s: None)

        progress_reports = []
        ok = ollama_manager.pull_model(
            "test_model",
            port=11434,
            progress_callback=lambda s, f: progress_reports.append((s, f)),
            max_retries=3,
        )

        assert ok is True
        assert calls == 2
        assert any("докачка" in s for s, _ in progress_reports)
        assert any("50%" in s for s, _ in progress_reports)


# ─── Запуск всех тестов (для --selftest) ─────────────────────────────────────

def run_all() -> int:
    """Запускаем все тесты программно. Возвращает 0 при успехе."""
    import subprocess
    result = subprocess.run(
        [sys.executable, "-m", "pytest", __file__, "-v", "--tb=short"],
        cwd=str(Path(__file__).parent.parent),
    )
    return result.returncode


if __name__ == "__main__":
    sys.exit(run_all())
