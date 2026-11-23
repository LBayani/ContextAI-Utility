"""
agent.py — чат-цикл, tools, Anti-Loop, Rolling Window, think.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections import Counter
from typing import Any, Callable

import httpx

import tools as tools_module

logger = logging.getLogger(__name__)


class _TaggedToolCallBuffer:
    """Hide and decode tool-call markup embedded in streamed model text."""
    OPEN_TAGS = ("<tool_call>", "<function_call>")

    def __init__(self):
        self.pending = ""
        self.inside_call = False
        self.close_tag = ""
        self.call_text = ""
        self.calls: list[dict] = []
        self.invalid_call = False

    def push(self, text: str) -> str:
        self.pending += text
        visible: list[str] = []
        while True:
            if not self.inside_call:
                matches = [(self.pending.find(tag), tag) for tag in self.OPEN_TAGS if self.pending.find(tag) >= 0]
                if matches:
                    marker, open_tag = min(matches, key=lambda pair: pair[0])
                    visible.append(self.pending[:marker])
                    self.pending = self.pending[marker + len(open_tag):]
                    self.close_tag = f"</{open_tag[1:-1]}>"
                    self.inside_call = True
                    continue
                keep = 0
                for open_tag in self.OPEN_TAGS:
                    for size in range(1, min(len(self.pending), len(open_tag) - 1) + 1):
                        if open_tag.startswith(self.pending[-size:]):
                            keep = max(keep, size)
                if keep:
                    visible.append(self.pending[:-keep])
                    self.pending = self.pending[-keep:]
                else:
                    visible.append(self.pending)
                    self.pending = ""
                break

            marker = self.pending.find(self.close_tag)
            if marker < 0:
                keep = 0
                for size in range(1, min(len(self.pending), len(self.close_tag) - 1) + 1):
                    if self.close_tag.startswith(self.pending[-size:]):
                        keep = size
                if keep:
                    self.call_text += self.pending[:-keep]
                    self.pending = self.pending[-keep:]
                else:
                    self.call_text += self.pending
                    self.pending = ""
                break

            self.call_text += self.pending[:marker]
            self.pending = self.pending[marker + len(self.close_tag):]
            self.inside_call = False
            self.close_tag = ""
            try:
                data = json.loads(self.call_text.strip())
                fn = data.get("function", data)
                name = fn.get("name")
                arguments = fn.get("arguments", {})
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                if not isinstance(name, str) or not isinstance(arguments, dict):
                    raise ValueError("Некорректная структура вызова")
                self.calls.append({"function": {"name": name, "arguments": arguments}})
            except Exception:
                self.invalid_call = True
            finally:
                self.call_text = ""
        return "".join(visible)

    def finish(self) -> tuple[str, list[dict], bool]:
        visible = ""
        if self.inside_call:
            self.call_text += self.pending
            self.pending = ""
            self.inside_call = False
            self.invalid_call = True
        else:
            visible = self.pending
            self.pending = ""
        return visible, self.calls, self.invalid_call

# ─── Anti-Loop ────────────────────────────────────────────────────────────────

def _tool_call_hash(name: str, arguments: dict) -> str:
    """Создаём хэш для пары (имя инструмента, нормализованные аргументы)."""
    key = json.dumps({"name": name, "args": arguments}, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(key.encode()).hexdigest()


_MODEL_LOAD_TIMEOUT = 600.0
_LOOP_TAIL_CHARS = 4000
_PUNCT_ONLY = re.compile(r"[\W_]+")


def _check_ngram_loop(text: str, n: int = 6, threshold: int = 4) -> bool:
    """
    Детектим зацикливание в сгенерированном тексте.
    Проверяем:
    1. Циклические повторы на хвосте потока (фразы длины k, повторенные >= threshold раз подряд).
    2. Повторяющиеся n-граммы в локальном окне на хвосте текста (не по всему документу, чтобы не прерывать таблицы и код).
    """
    # Смотрим только на хвост: проверка вызывается на каждом токене, и разбор
    # всего ответа делал бы её квадратичной на длинных ответах.
    tail = text[-_LOOP_TAIL_CHARS:]
    # Токены из одной пунктуации (разделители таблиц "|", "---", маркеры
    # списков, скобки кода) повторяются естественно — их не учитываем.
    words = [word for word in tail.split() if not _PUNCT_ONLY.fullmatch(word)]
    if len(words) < n * threshold:
        return False

    # 1. Проверка непрерывного циклического повторения на конце (период k от 1 до 25 слов)
    # Короткие периоды требуют больше повторов: «0 0 0 0» в коде или
    # «да да да» — ещё не зацикливание, а 12 одинаковых слов подряд — уже да.
    for k in range(1, 26):
        reps = max(threshold, -(-12 // k))
        if len(words) < reps * k:
            continue
        unit = words[-k:]
        is_loop = True
        for rep in range(1, reps):
            segment = words[-(rep + 1) * k : -rep * k]
            if segment != unit:
                is_loop = False
                break
        if is_loop:
            return True

    # 2. Локальное окно на хвосте генерации (не по всему тексту, чтобы таблицы и код не вызывали ложных сбоев)
    window_size = max(n * threshold * 2, 60)
    tail_words = words[-window_size:] if len(words) > window_size else words
    if len(tail_words) >= n * threshold:
        ngrams = [" ".join(tail_words[i : i + n]) for i in range(len(tail_words) - n + 1)]
        counter = Counter(ngrams)
        if any(count >= threshold for count in counter.values()):
            return True

    return False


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
    - Удаляем только законченные ветки user/assistant (включая связанные tool/tool_calls).
    - Изображения старых сообщений (как msg['images'], так и content image_url) удаляем первыми.
    """
    if prompt_eval_count < num_ctx * max_fraction:
        return messages

    if len(messages) <= 2:
        return messages  # Нечего удалять

    result = [dict(m) for m in messages]

    # Шаг 1: Очищаем изображения из старых сообщений (до последнего хода)
    for i in range(1, len(result) - 1):
        msg = result[i]
        # 1.1. Нативный формат Ollama: msg["images"] = [base64_str, ...]
        if msg.get("images"):
            msg_copy = dict(msg)
            msg_copy.pop("images", None)
            result[i] = msg_copy
        # 1.2. Формат OpenAI: content = [{"type": "image_url", ...}, ...]
        if isinstance(msg.get("content"), list):
            new_content = [
                c for c in msg["content"]
                if not (isinstance(c, dict) and c.get("type") == "image_url")
            ]
            if new_content != msg["content"]:
                result[i] = {**result[i], "content": new_content}

    # Шаг 2: Удаляем старые ходы целиком (user + assistant + связанные tool сообщения).
    # Сохраняем системный промпт (индекс 0) и последний ход пользователя.
    while True:
        first_user_idx = None
        for idx in range(1, len(result)):
            if result[idx].get("role") == "user":
                first_user_idx = idx
                break

        if first_user_idx is None:
            break

        # Находим следующий user-ход (границу текущего хода)
        next_user_idx = None
        for idx in range(first_user_idx + 1, len(result)):
            if result[idx].get("role") == "user":
                next_user_idx = idx
                break

        # Если следующего хода нет, значит это последний ход пользователя — его сохраняем
        if next_user_idx is None:
            break

        # Удаляем весь первый ход: от first_user_idx до next_user_idx
        del result[first_user_idx:next_user_idx]

        if len(result) <= 3:
            break

    return result


# ─── Время удержания модели в памяти ─────────────────────────────────────────

_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600}
SHARED_GPU_KEEP_ALIVE_SECONDS = 300


def _duration_seconds(value: Any) -> float | None:
    """'60m' → 3600, '10s' → 10, 300 → 300; None, если формат непонятен."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip().lower()
    match = re.fullmatch(r"(-?\d+(?:\.\d+)?)([smh]?)", text)
    if not match:
        return None
    return float(match.group(1)) * _DURATION_UNITS.get(match.group(2) or "s", 1)


def effective_keep_alive(cfg: dict) -> str:
    """
    Сколько модель остаётся в видеопамяти после запроса. В режиме
    «не мешать другим ИИ-задачам» (share_gpu, по умолчанию) не дольше 5 минут:
    между вызовами память свободна, а прогрев при показе окна прячет загрузку.
    """
    profile = cfg.get("profile") or {}
    keep_alive = profile.get("keep_alive", cfg.get("keep_alive", "10m"))
    if not cfg.get("share_gpu", True):
        return str(keep_alive)
    seconds = _duration_seconds(keep_alive)
    if seconds is None or seconds < 0 or seconds > SHARED_GPU_KEEP_ALIVE_SECONDS:
        return f"{SHARED_GPU_KEEP_ALIVE_SECONDS // 60}m"
    return str(keep_alive)


# ─── Чат-цикл ─────────────────────────────────────────────────────────────────

class Agent:
    def __init__(self, app_cfg: dict):
        self.cfg = app_cfg
        self._stop_event = threading.Event()
        # True только пока выполняется действие, распознанное из текста
        # пользователя (не вызов инструмента, придуманный моделью).
        self.user_action_in_progress = False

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
        # Large local models can spend several minutes loading on first use.
        # Keep connect failures short while allowing the streaming response to
        # arrive; HTTPX's scalar timeout is an inactivity timeout per read.
        # Only the first request of a run may include loading the model, so
        # it gets at least _MODEL_LOAD_TIMEOUT; later tool iterations honour
        # the configured agent_timeout.
        try:
            configured_timeout = max(float(self.cfg.get("agent_timeout", 120)), 5.0)
        except (TypeError, ValueError):
            configured_timeout = 120.0
        num_ctx = self.cfg.get("num_ctx", 8192)
        deep_thinking = self.cfg.get("deep_thinking", False)
        capabilities = self.cfg.get("capabilities", {})
        capabilities_known = capabilities.get("available", any(
            key in capabilities for key in ("vision", "tools", "thinking")
        ))
        if capabilities_known and not capabilities.get("vision", False) and any(
            bool(message.get("images")) for message in messages if isinstance(message, dict)
        ):
            on_error(f"Модель «{model}» не поддерживает изображения. Выберите модель с поддержкой vision.")
            return

        tool_schemas = tools_module.get_schema()
        try:
            import extensions
            tool_schemas.extend(extensions.get_all_extension_schemas())
        except Exception:
            logger.exception("Не удалось загрузить схемы расширений")
        has_attached_images = any(bool(message.get("images")) for message in messages)
        if has_attached_images:
            filesystem_tools = {"list_dir", "read_text_file", "file_info", "search_files", "move_file",
                                "delete_to_recycle_bin", "open_path", "create_folder", "create_folders",
                                "write_text_file"}
            tool_schemas = [
                schema for schema in tool_schemas
                if schema.get("function", {}).get("name") not in filesystem_tools
            ]
        if not self.cfg.get("tools_modify_enabled", False):
            modification_tools = {"move_file", "sort_files_by_type", "delete_to_recycle_bin",
                                  "create_folder", "create_folders", "write_text_file"}
            tool_schemas = [
                schema for schema in tool_schemas
                if schema.get("function", {}).get("name") not in modification_tools
            ]
        if (capabilities_known and not capabilities.get("tools", False)) or self.cfg.get("disable_tools"):
            tool_schemas = []
        available_tool_names = {
            schema.get("function", {}).get("name") for schema in tool_schemas
        }

        # Anti-Loop счётчики
        tool_call_counter: Counter = Counter()
        iteration = 0
        accumulated_text = ""
        accumulated_think = ""
        prompt_eval_count = 0

        current_messages = list(messages)

        # A direct, explicit action from the UI is deterministic. Small local
        # models often describe a tool call in their reasoning without
        # emitting the structured tool_calls field; execute this marked action
        # through the same confirmation callback before asking the model.
        requested_action = next(
            (message.get("contextai_action") for message in reversed(current_messages)
             if isinstance(message, dict) and isinstance(message.get("contextai_action"), dict)),
            None,
        )
        if requested_action and requested_action.get("name") == "sort_files_by_type":
            if self._stop():
                return
            self.user_action_in_progress = True
            try:
                result = on_tool_call("sort_files_by_type", {
                    "path": requested_action.get("path", ""),
                    "per_file": bool(requested_action.get("per_file", False)),
                    "create_summary": bool(requested_action.get("create_summary", False)),
                })
            finally:
                self.user_action_in_progress = False
            if result.get("ok"):
                response_text = str(result.get("data", "Сортировка выполнена."))
            else:
                response_text = f"Не удалось выполнить сортировку: {result.get('data', 'неизвестная ошибка')}"
            on_token(response_text)
            on_done({"iterations": 0, "prompt_eval_count": 0, "think_length": 0})
            return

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
                    "options": options,
                    "keep_alive": effective_keep_alive(self.cfg),
                }
                if tool_schemas:
                    payload["tools"] = tool_schemas
                # Некоторые модели явно отклоняют think, другие поддерживают
                # только именные уровни. Отправляем параметр лишь при известных
                # метаданных и в формате, который модель объявила в /api/show.
                if capabilities_known and capabilities.get("thinking"):
                    values = capabilities.get("thinking_values")
                    if isinstance(values, list) and values:
                        boolean_values = [value for value in values if isinstance(value, bool)]
                        string_values = [value for value in values if isinstance(value, str)]
                        if boolean_values:
                            payload["think"] = bool(deep_thinking) if bool(deep_thinking) in boolean_values else None
                        elif string_values:
                            preferred = ("high", "max") if deep_thinking else ("low",)
                            selected = next((value for level in preferred for value in string_values if value.casefold() == level), None)
                            payload["think"] = selected or (string_values[-1] if deep_thinking else string_values[0])
                    else:
                        payload["think"] = bool(deep_thinking)

                chunk_text = ""
                chunk_think = ""
                tool_calls_raw: list[dict] = []
                tagged_calls = _TaggedToolCallBuffer()

                def emit_visible_content(value: str) -> None:
                    nonlocal chunk_text, accumulated_text
                    if not value:
                        return
                    chunk_text += value
                    accumulated_text += value
                    on_token(value)

                timeout = max(configured_timeout, _MODEL_LOAD_TIMEOUT) if iteration == 1 else configured_timeout
                try:
                    request_timeout = httpx.Timeout(timeout, connect=10.0, write=60.0, pool=10.0)
                    with httpx.Client(timeout=request_timeout) as client:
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
                                    visible = tagged_calls.push(content)
                                    emit_visible_content(visible)
                                    if visible and _check_ngram_loop(accumulated_text):
                                        logger.warning("Обнаружено зацикливание в ответе")
                                        on_error("Обнаружено зацикливание. Генерация остановлена.")
                                        return

                                # Tool calls
                                if msg.get("tool_calls"):
                                    tool_calls_raw.extend(msg["tool_calls"])

                                if chunk.get("done"):
                                    break

                    remaining_text, tagged_tool_calls, invalid_tagged_call = tagged_calls.finish()
                    emit_visible_content(remaining_text)
                    if _check_ngram_loop(accumulated_text):
                        on_error("Обнаружено зацикливание. Генерация остановлена.")
                        return
                    if tagged_tool_calls:
                        tool_calls_raw.extend(tagged_tool_calls)
                    elif invalid_tagged_call:
                        emit_visible_content("\n[Модель вернула некорректный вызов инструмента.]\n")

                except httpx.RequestError as exc:
                    if isinstance(exc, httpx.TimeoutException):
                        on_error(f"Тайм-аут Ollama при ответе модели «{model}» (ожидание до {timeout} с). Модель может загружаться или отвечать дольше обычного.")
                    else:
                        on_error(f"Ollama не отвечает: {exc}")
                    return
                except httpx.HTTPStatusError as exc:
                    detail = exc.response.text.strip()
                    try:
                        error_json = exc.response.json()
                        detail = str(error_json.get("error", detail))
                    except Exception:
                        pass
                    on_error(f"Ошибка Ollama API ({exc.response.status_code}): {detail[:600] or exc.response.reason_phrase}")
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
                    if name not in available_tool_names:
                        result = {"ok": False, "data": "Этот инструмент недоступен для текущего запроса."}
                    else:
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
        keep_alive = effective_keep_alive(self.cfg)
        try:
            httpx.post(
                f"{url}/api/generate",
                json={"model": model, "prompt": "", "keep_alive": keep_alive},
                timeout=5,
            )
        except Exception:
            pass  # Прогрев — best-effort
