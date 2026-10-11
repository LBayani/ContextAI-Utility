"""
agent.py — чат-цикл, tools, Anti-Loop, Rolling Window, think.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import Counter
from typing import Any, Callable, Generator, Iterable

import httpx

import tools as tools_module

logger = logging.getLogger(__name__)

# ─── Anti-Loop ────────────────────────────────────────────────────────────────

def _tool_call_hash(name: str, arguments: dict) -> str:
    """Создаём хэш для пары (имя инструмента, нормализованные аргументы)."""
    key = json.dumps({"name": name, "args": arguments}, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(key.encode()).hexdigest()


def _check_ngram_loop(text: str, n: int = 6, threshold: int = 4) -> bool:
    """Детектим повторяющиеся n-граммы в тексте (признак зацикливания)."""
    words = text.split()
    if len(words) < n * threshold:
        return False
    ngrams = [" ".join(words[i:i+n]) for i in range(len(words) - n + 1)]
    counter = Counter(ngrams)
    return any(count >= threshold for count in counter.values())


# ─── Rolling Window ───────────────────────────────────────────────────────────

def trim_messages(
    messages: list[dict],
    num_ctx: int,
    prompt_eval_count: int = 0,
    max_fraction: float = 0.8,
) -> list[dict]:
    """
    Удаляем старые сообщения при приближении к лимиту контекста.
    Правила:
    - Сохраняем первое сообщение (system prompt) и блок контекста.
    - Удаляем только целые пары user/assistant.
    - Пары tool_call/tool_result удаляем только вместе.
    - Изображения старых сообщений удаляем первыми.
    """
    if prompt_eval_count < num_ctx * max_fraction:
        return messages

    if len(messages) <= 2:
        return messages  # Нечего удалять

    # Первый — system prompt; дальше ищем что удалить
    result = list(messages)
    # Сначала убираем изображения из старых сообщений
    for i in range(1, len(result) - 1):
        msg = result[i]
        if isinstance(msg.get("content"), list):
            new_content = [
                c for c in msg["content"]
                if not (isinstance(c, dict) and c.get("type") == "image_url")
            ]
            if new_content != msg["content"]:
                result[i] = {**msg, "content": new_content}

    # Удаляем пары сообщений, начиная с самых старых (после системного промпта)
    while len(result) > 3:
        # Ищем первую пару user/assistant, которую можно удалить
        removed = False
        for i in range(1, len(result) - 1):
            role = result[i].get("role")
            if role == "user":
                # Проверяем, что за ней идёт assistant (или tool_call)
                if i + 1 < len(result) and result[i + 1].get("role") == "assistant":
                    result.pop(i + 1)
                    result.pop(i)
                    removed = True
                    break
        if not removed:
            break

    return result


# ─── Чат-цикл ─────────────────────────────────────────────────────────────────

class Agent:
    def __init__(self, app_cfg: dict):
        self.cfg = app_cfg
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def _stop(self) -> bool:
        return self._stop_event.is_set()

    def stream_chat(
        self,
        messages: list[dict],
        on_token: Callable[[str], None],
        on_think: Callable[[str], None],
        on_tool_call: Callable[[str, dict], dict],
        on_done: Callable[[dict], None],
        on_error: Callable[[str], None],
    ) -> None:
        """
        Запускает агентный цикл. Вызывается в отдельном потоке.
        on_token(text) — каждый токен ответа
        on_think(text) — текст рассуждения
        on_tool_call(name, args) -> result_dict — исполнитель инструментов (с подтверждением)
        on_done(stats) — по завершении
        on_error(msg) — при ошибке
        """
        self._stop_event.clear()

        ollama_url = self._get_ollama_url()
        profile = self.cfg.get("profile", {})
        model = self.cfg.get("model", "qwen3-vl:2b")
        max_iter = self.cfg.get("agent_max_iterations", 8)
        timeout = self.cfg.get("agent_timeout", 120)
        num_ctx = self.cfg.get("num_ctx", 8192)
        deep_thinking = self.cfg.get("deep_thinking", False)

        tool_schemas = tools_module.get_schema()
        # TODO: добавить схемы расширений (extensions.py)

        # Anti-Loop счётчики
        tool_call_counter: Counter = Counter()
        iteration = 0
        accumulated_text = ""
        accumulated_think = ""
        prompt_eval_count = 0

        current_messages = list(messages)

        try:
            while iteration < max_iter and not self._stop():
                iteration += 1

                options = {
                    "num_ctx": num_ctx,
                    "temperature": self.cfg.get("temperature", 0.7),
                    "repeat_penalty": self.cfg.get("repeat_penalty", 1.1),
                    "top_p": self.cfg.get("top_p", 0.9),
                    "top_k": self.cfg.get("top_k", 40),
                    "num_predict": self.cfg.get("num_predict", -1),
                }
                seed = self.cfg.get("seed", -1)
                if seed >= 0:
                    options["seed"] = seed
                if profile.get("num_gpu") is not None:
                    options["num_gpu"] = profile["num_gpu"]
                if profile.get("num_thread"):
                    options["num_thread"] = profile["num_thread"]

                payload: dict[str, Any] = {
                    "model": model,
                    "messages": current_messages,
                    "stream": True,
                    "tools": tool_schemas,
                    "options": options,
                    "keep_alive": profile.get("keep_alive", self.cfg.get("keep_alive", "10m")),
                }
                if deep_thinking:
                    payload["think"] = True

                chunk_text = ""
                chunk_think = ""
                tool_calls_raw: list[dict] = []

                try:
                    with httpx.Client(timeout=timeout) as client:
                        with client.stream("POST", f"{ollama_url}/api/chat",
                                           json=payload) as response:
                            response.raise_for_status()
                            for line in response.iter_lines():
                                if self._stop():
                                    break
                                if not line:
                                    continue
                                try:
                                    chunk = json.loads(line)
                                except json.JSONDecodeError:
                                    continue

                                # Обновляем статистику контекста
                                if "prompt_eval_count" in chunk:
                                    prompt_eval_count = chunk["prompt_eval_count"]

                                msg = chunk.get("message", {})

                                # Рассуждения (think)
                                think_part = msg.get("thinking", "")
                                if think_part:
                                    chunk_think += think_part
                                    accumulated_think += think_part
                                    on_think(think_part)

                                # Текст ответа
                                content = msg.get("content", "")
                                if content:
                                    chunk_text += content
                                    accumulated_text += content
                                    on_token(content)

                                    # Проверка n-грамм
                                    if _check_ngram_loop(accumulated_text):
                                        logger.warning("Обнаружено зацикливание в ответе")
                                        on_error("Обнаружено зацикливание. Генерация остановлена.")
                                        return

                                # Tool calls
                                if msg.get("tool_calls"):
                                    tool_calls_raw.extend(msg["tool_calls"])

                                if chunk.get("done"):
                                    break

                except httpx.RequestError as exc:
                    on_error(f"Ollama не отвечает: {exc}")
                    return
                except httpx.HTTPStatusError as exc:
                    on_error(f"Ошибка Ollama API: {exc.response.status_code}")
                    return

                if self._stop():
                    break

                # Если нет вызовов инструментов — финиш
                if not tool_calls_raw:
                    break

                # Обрабатываем вызовы инструментов
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": chunk_text or "",
                    "tool_calls": tool_calls_raw,
                }
                current_messages.append(assistant_msg)

                for tc in tool_calls_raw:
                    fn = tc.get("function", {})
                    name = fn.get("name", "")
                    args = fn.get("arguments", {})
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception:
                            args = {}

                    # Anti-Loop: хэш вызова
                    call_hash = _tool_call_hash(name, args)
                    tool_call_counter[call_hash] += 1
                    if tool_call_counter[call_hash] >= 3:
                        logger.warning("Anti-Loop: повторный вызов %s заблокирован", name)
                        tool_result = {
                            "role": "tool",
                            "name": name,
                            "content": "Повторный вызов заблокирован. Измените стратегию.",
                        }
                        current_messages.append(tool_result)
                        continue

                    # Выполняем инструмент
                    result = on_tool_call(name, args)
                    result_str = json.dumps(result, ensure_ascii=False)[:self.cfg.get("max_tool_result_chars", 8000)]

                    current_messages.append({
                        "role": "tool",
                        "name": name,
                        "content": result_str,
                    })

                # Rolling Window
                current_messages = trim_messages(
                    current_messages, num_ctx, prompt_eval_count
                )

        except Exception as exc:
            logger.exception("Ошибка агентного цикла: %s", exc)
            on_error(f"Внутренняя ошибка: {exc}")
            return

        on_done({
            "iterations": iteration,
            "prompt_eval_count": prompt_eval_count,
            "think_length": len(accumulated_think),
        })

    def _get_ollama_url(self) -> str:
        port = self.cfg.get("ollama_port", 11434)
        return f"http://127.0.0.1:{port}"

    def warmup(self, model: str | None = None) -> None:
        """Прогрев модели: пустой запрос с keep_alive чтобы модель оказалась в VRAM."""
        model = model or self.cfg.get("model", "qwen3-vl:2b")
        url = self._get_ollama_url()
        profile = self.cfg.get("profile", {})
        keep_alive = profile.get("keep_alive", self.cfg.get("keep_alive", "10m"))
        try:
            httpx.post(
                f"{url}/api/generate",
                json={"model": model, "prompt": "", "keep_alive": keep_alive},
                timeout=5,
            )
        except Exception:
            pass  # Прогрев — best-effort
