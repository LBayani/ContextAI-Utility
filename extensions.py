"""Загрузка доверенных Python-скилов и подключение локальных MCP-серверов."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import json
import logging
import re
import threading
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Callable, Optional, get_args, get_origin

logger = logging.getLogger(__name__)
MAX_ACTIVE_TOOLS = 8
_skill_tools: dict[str, Callable] = {}
_mcp_tools: dict[str, dict] = {}
_mcp_sessions: dict[str, dict] = {}
_mcp_loop: Optional[asyncio.AbstractEventLoop] = None
_mcp_thread: Optional[threading.Thread] = None
_lock = threading.RLock()


def _compute_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json_type(annotation: Any) -> dict:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if annotation in (str, int, float, bool):
        return {str: {"type": "string"}, int: {"type": "integer"}, float: {"type": "number"}, bool: {"type": "boolean"}}[annotation]
    if origin in (list, tuple, set):
        return {"type": "array", "items": _json_type(args[0]) if args else {"type": "string"}}
    if origin is dict:
        return {"type": "object"}
    if origin is not None and type(None) in args:
        other = next((arg for arg in args if arg is not type(None)), str)
        return _json_type(other)
    return {"type": "string"}


def _skill_schema(name: str, fn: Callable) -> dict:
    try:
        hints = __import__("typing").get_type_hints(fn)
    except Exception:
        hints = {}
    properties, required = {}, []
    for param_name, param in inspect.signature(fn).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        schema = _json_type(hints.get(param_name, param.annotation))
        if param.default is not param.empty:
            schema["default"] = param.default
        else:
            required.append(param_name)
        properties[param_name] = schema
    return {"type": "function", "function": {
        "name": name, "description": (fn.__doc__ or "").strip(),
        "parameters": {"type": "object", "properties": properties, "required": required},
    }}


def load_skill(path: Path, confirmed_hashes: dict[str, str]) -> tuple[bool, str, list[dict]]:
    """Загрузить skill только при совпадении заранее подтверждённого SHA256."""
    path = Path(path).resolve()
    sha = _compute_sha256(path)
    if confirmed_hashes.get(str(path)) != sha:
        return False, sha, []
    if path.suffix.lower() == ".md":
        return True, sha, []
    module_name = "contextai_skill_" + re.sub(r"\W+", "_", path.stem)
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if not spec or not spec.loader:
            raise ImportError("Не удалось создать загрузчик скила")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        schemas = []
        with _lock:
            for old_name in [n for n in _skill_tools if n.startswith(f"skill_{path.stem}_")]:
                _skill_tools.pop(old_name, None)
            for name, fn in inspect.getmembers(module, inspect.isfunction):
                if name.startswith("_") or not fn.__doc__ or fn.__module__ != module_name:
                    continue
                tool_name = f"skill_{path.stem}_{name}"
                _skill_tools[tool_name] = fn
                schemas.append({"name": tool_name, "description": fn.__doc__.strip(), "function": fn})
        logger.info("Загружен скил %s: %d инструментов", path.name, len(schemas))
        return True, sha, schemas
    except Exception as exc:
        logger.exception("Ошибка загрузки скила %s", path)
        return False, sha, []


def execute_skill(name: str, arguments: dict) -> dict:
    with _lock:
        fn = _skill_tools.get(name)
    if not fn:
        return {"ok": False, "data": f"Скил-инструмент не найден: {name}"}
    try:
        return {"ok": True, "data": fn(**arguments)}
    except Exception as exc:
        logger.exception("Ошибка скила %s", name)
        return {"ok": False, "data": str(exc)}


def unload_skill(file_name: str) -> None:
    stem = Path(file_name).stem
    with _lock:
        for name in [n for n in _skill_tools if n.startswith(f"skill_{stem}_")]:
            _skill_tools.pop(name, None)


def _get_mcp_loop() -> asyncio.AbstractEventLoop:
    global _mcp_loop, _mcp_thread
    if _mcp_loop is None or not _mcp_loop.is_running():
        _mcp_loop = asyncio.new_event_loop()
        _mcp_thread = threading.Thread(target=_mcp_loop.run_forever, daemon=True, name="mcp-event-loop")
        _mcp_thread.start()
    return _mcp_loop


def connect_mcp_server(server_cfg: dict) -> dict:
    """Открыть MCP stdio/Streamable HTTP transport до отключения сервера."""
    name = str(server_cfg.get("name", "")).strip()
    command = str(server_cfg.get("command", "")).strip()
    args = server_cfg.get("args", [])
    url = str(server_cfg.get("url", "")).strip()
    if (not name or (not url and not command)
            or (url and not url.lower().startswith(("http://", "https://")))
            or not isinstance(args, list) or not all(isinstance(x, str) for x in args)):
        return {"ok": False, "error": "Некорректные параметры MCP-сервера"}
    try:
        from mcp import ClientSession  # type: ignore
        if url:
            from mcp.client.streamable_http import streamable_http_client  # type: ignore
        else:
            from mcp import StdioServerParameters  # type: ignore
            from mcp.client.stdio import stdio_client  # type: ignore
        loop = _get_mcp_loop()

        async def _connect():
            await _disconnect_async(name)
            loop = asyncio.get_running_loop()
            ready = loop.create_future()
            close_event = asyncio.Event()
            task_holder: dict[str, asyncio.Task] = {}

            async def _connection_lifecycle():
                active_tool_names: list[str] = []
                try:
                    async with AsyncExitStack() as stack:
                        if url:
                            read, write, *_ = await stack.enter_async_context(
                                streamable_http_client(url, headers=server_cfg.get("headers") or None)
                            )
                        else:
                            read, write = await stack.enter_async_context(
                                stdio_client(StdioServerParameters(
                                    command=command,
                                    args=args,
                                    env=server_cfg.get("env") or None,
                                ))
                            )
                        session = await stack.enter_async_context(ClientSession(read, write))
                        await session.initialize()
                        listed = await session.list_tools()
                        tools = {}
                        for tool in listed.tools:
                            public_name = f"mcp_{name}_{tool.name}"
                            tools[public_name] = {
                                "session": session,
                                "original_name": tool.name,
                                "description": tool.description or "",
                                "schema": (getattr(tool, "inputSchema", None)
                                           or getattr(tool, "input_schema", None)
                                           or {"type": "object", "properties": {}}),
                            }
                        active_tool_names = list(tools)
                        with _lock:
                            _mcp_sessions[name] = {
                                "session": session,
                                "tools": active_tool_names,
                                "close_event": close_event,
                                "task": task_holder["task"],
                            }
                            _mcp_tools.update(tools)
                        if not ready.done():
                            ready.set_result(len(tools))
                        await close_event.wait()
                except Exception as exc:
                    if not ready.done():
                        ready.set_exception(exc)
                    else:
                        logger.exception("Соединение с MCP %s завершилось с ошибкой", name)
                finally:
                    with _lock:
                        for tool_name in active_tool_names:
                            _mcp_tools.pop(tool_name, None)
                        current = _mcp_sessions.get(name)
                        if current and current.get("task") is task_holder.get("task"):
                            _mcp_sessions.pop(name, None)

            task_holder["task"] = loop.create_task(_connection_lifecycle())
            try:
                return await ready
            except Exception:
                task_holder["task"].cancel()
                await asyncio.gather(task_holder["task"], return_exceptions=True)
                raise

        count = asyncio.run_coroutine_threadsafe(_connect(), loop).result(timeout=20)
        return {"ok": True, "tools": count}
    except Exception as exc:
        logger.exception("Ошибка подключения MCP %s", name)
        return {"ok": False, "error": str(exc)}


async def _disconnect_async(name: str) -> None:
    with _lock:
        record = _mcp_sessions.get(name)
    if record:
        record["close_event"].set()
        await asyncio.wait_for(record["task"], timeout=10)


def disconnect_mcp_server(name: str) -> None:
    with _lock:
        if name not in _mcp_sessions:
            return
    loop = _get_mcp_loop()
    asyncio.run_coroutine_threadsafe(_disconnect_async(name), loop).result(timeout=10)


def shutdown_extensions() -> None:
    """Закрыть все активные MCP transport/session перед выходом."""
    if not _mcp_sessions or not _mcp_loop or not _mcp_loop.is_running():
        return
    async def _close_all():
        for server_name in list(_mcp_sessions):
            await _disconnect_async(server_name)
    try:
        asyncio.run_coroutine_threadsafe(_close_all(), _mcp_loop).result(timeout=10)
    except Exception:
        logger.exception("Не удалось корректно закрыть MCP-сессии")


def execute_mcp(name: str, arguments: dict, timeout: float = 30.0) -> dict:
    with _lock:
        info = _mcp_tools.get(name)
    if not info:
        return {"ok": False, "data": f"MCP-инструмент не найден: {name}"}
    try:
        async def _call():
            return await info["session"].call_tool(info["original_name"], arguments=arguments)
        result = asyncio.run_coroutine_threadsafe(_call(), _get_mcp_loop()).result(timeout=timeout)
        data = "\n".join(getattr(item, "text", json.dumps(getattr(item, "model_dump", lambda: str(item))(), ensure_ascii=False)) for item in (result.content or []))
        if getattr(result, "isError", getattr(result, "is_error", False)):
            return {"ok": False, "data": data or "MCP-сервер вернул ошибку"}
        return {"ok": True, "data": data or "Операция выполнена"}
    except Exception as exc:
        logger.exception("Ошибка вызова MCP %s", name)
        return {"ok": False, "data": str(exc)}


def execute_extension_tool(name: str, arguments: dict) -> dict:
    if name.startswith("skill_"):
        return execute_skill(name, arguments)
    if name.startswith("mcp_"):
        return execute_mcp(name, arguments)
    return {"ok": False, "data": f"Расширение не найдено: {name}"}


def get_all_extension_schemas() -> list[dict]:
    schemas = []
    with _lock:
        skills = list(_skill_tools.items())
        mcp_tools = list(_mcp_tools.items())
    schemas.extend(_skill_schema(name, fn) for name, fn in skills)
    for name, info in mcp_tools:
        schemas.append({"type": "function", "function": {
            "name": name, "description": info["description"], "parameters": info["schema"]}})
    return schemas[:MAX_ACTIVE_TOOLS]


def get_extension_status() -> dict:
    """Сведения о подключении и инструментах для панели расширений."""
    with _lock:
        skill_count = len(_skill_tools)
        mcp_count = len(_mcp_tools)
        connected = list(_mcp_sessions)
    total = skill_count + mcp_count
    return {
        "active_tools": min(total, MAX_ACTIVE_TOOLS),
        "available_tools": total,
        "tool_limit": MAX_ACTIVE_TOOLS,
        "connected_mcp": connected,
    }


def load_configured_extensions(config: dict, skills_dir: Path) -> None:
    """Поднять подтверждённые скилы и включённые MCP при старте приложения."""
    for item in config.get("skills", []):
        if not item.get("enabled", True):
            continue
        path = (Path(skills_dir) / item.get("file", "")).resolve()
        if path.parent != Path(skills_dir).resolve() or not path.is_file():
            logger.warning("Пропущен скил с недопустимым или отсутствующим путём: %s", item.get("file"))
            continue
        ok, _, _ = load_skill(path, {str(path): item.get("sha256", "")})
        if not ok:
            logger.warning("Скил %s не загружен: файл изменён или содержит ошибку", path.name)
    for server in config.get("mcp_servers", []):
        if server.get("enabled", True):
            result = connect_mcp_server(server)
            if not result["ok"]:
                logger.warning("MCP %s не подключён: %s", server.get("name"), result.get("error"))
