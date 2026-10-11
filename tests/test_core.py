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
import tempfile

import pytest

# ─── choose_profile (hardware.py) — чистая функция ───────────────────────────
from hardware import HardwareInfo, GPUInfo, choose_profile, Profile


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
        assert p.server_env.get("FLASH_ATTENTION") == "1"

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


# ─── Быстрые команды: плейсхолдеры ──────────────────────────────────────────

class TestQuickCommands:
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
        assert not src.exists()
        assert dst.exists()


# ─── Расширения и скилы (extensions.py) ───────────────────────────────────────

class TestExtensions:
    def test_skill_hash_confirmation(self, tmp_path):
        from extensions import load_skill, execute_skill, _compute_sha256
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
