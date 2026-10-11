"""
extensions.py — скилы (.py) и MCP-серверы.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

MAX_ACTIVE_TOOLS = 8

# ─── Скилы ────────────────────────────────────────────────────────────────────

_skill_tools: dict[str, Callable] = {}


def _compute_sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def load_skill(path: Path, confirmed_hashes: dict[str, str]) -> tuple[bool, str, list[dict]]:
    """
    Загружаем скил из .py файла.
    confirmed_hashes: {path_str: sha256}
    Возвращает (ok, sha256, [tool_schemas])
    """
    sha = _compute_sha256(path)

    # Проверяем подтверждение
    stored = confirmed_hashes.get(str(path))
    if stored != sha:
        return False, sha, []  # Требует подтверждения

    try:
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        schemas = []
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            if name.startswith("_"):
                continue
            if not fn.__doc__:
                continue
            skill_name = f"skill_{path.stem}_{name}"
            _skill_tools[skill_name] = fn
            schemas.append({
                "name": skill_name,
                "description": fn.__doc__.strip(),
                "function": fn,
            })
        logger.info("Загружен скил %s: %d инструментов", path.name, len(schemas))
        return True, sha, schemas
    except Exception as exc:
        logger.error("Ошибка загрузки скила %s: %s", path, exc)
        return False, sha, []


def execute_skill(name: str, arguments: dict) -> dict:
    """Выполняем инструмент скила."""
    fn = _skill_tools.get(name)
    if not fn:
        return {"ok": False, "data": f"Скил-инструмент не найден: {name}"}
    try:
        result = fn(**arguments)
        return {"ok": True, "data": result}
    except Exception as exc:
        logger.error("Ошибка скила %s: %s", name, exc)
        return {"ok": False, "data": str(exc)}


# ─── MCP ─────────────────────────────────────────────────────────────────────

_mcp_tools: dict[str, Any] = {}  # name -> tool_info
_mcp_sessions: dict[str, Any] = {}
_mcp_loop: Optional[asyncio.AbstractEventLoop] = None
_mcp_thread: Optional[threading.Thread] = None


def _get_mcp_loop() -> asyncio.AbstractEventLoop:
    global _mcp_loop, _mcp_thread
    if _mcp_loop is None or not _mcp_loop.is_running():
        _mcp_loop = asyncio.new_event_loop()
        _mcp_thread = threading.Thread(
            target=_mcp_loop.run_forever,
            daemon=True,
            name="mcp-event-loop",
        )
        _mcp_thread.start()
    return _mcp_loop


def connect_mcp_server(server_cfg: dict) -> bool:
    """
    Подключаемся к MCP-серверу (stdio или HTTP).
    server_cfg: {name, command, args, enabled}
    """
    try:
        from mcp import ClientSession, StdioServerParameters  # type: ignore
        from mcp.client.stdio import stdio_client  # type: ignore

        name = server_cfg.get("name", "mcp")
        command = server_cfg.get("command", "")
        args = server_cfg.get("args", [])

        loop = _get_mcp_loop()

        async def _connect():
            params = StdioServerParameters(command=command, args=args)
            read, write = await stdio_client(params).__aenter__()
            session = ClientSession(read, write)
            await session.initialize()
            tools = await session.list_tools()
            _mcp_sessions[name] = session
            for tool in tools.tools:
                tool_name = f"mcp_{name}_{tool.name}"
                _mcp_tools[tool_name] = {
                    "session": session,
                    "original_name": tool.name,
                    "description": tool.description or "",
                    "schema": tool.inputSchema,
                }
            logger.info("MCP сервер %s: %d инструментов", name, len(tools.tools))

        future = asyncio.run_coroutine_threadsafe(_connect(), loop)
        future.result(timeout=10)
        return True
    except Exception as exc:
        logger.error("Ошибка подключения MCP %s: %s", server_cfg.get("name"), exc)
        return False


def execute_mcp(name: str, arguments: dict, timeout: float = 30.0) -> dict:
    """Выполняем MCP-инструмент."""
    tool_info = _mcp_tools.get(name)
    if not tool_info:
        return {"ok": False, "data": f"MCP-инструмент не найден: {name}"}

    try:
        loop = _get_mcp_loop()
        session = tool_info["session"]
        original_name = tool_info["original_name"]

        async def _call():
            result = await session.call_tool(original_name, arguments=arguments)
            return result

        future = asyncio.run_coroutine_threadsafe(_call(), loop)
        result = future.result(timeout=timeout)
        return {"ok": True, "data": str(result)}
    except TimeoutError:
        return {"ok": False, "data": f"Таймаут MCP-инструмента {name}"}
    except Exception as exc:
        logger.error("Ошибка MCP %s: %s", name, exc)
        return {"ok": False, "data": str(exc)}


def get_all_extension_schemas() -> list[dict]:
    """Возвращает схемы всех активных расширений."""
    schemas = []
    for name, fn in _skill_tools.items():
        schemas.append({
            "type": "function",
            "function": {
                "name": name,
                "description": (fn.__doc__ or "").strip(),
                "parameters": {"type": "object", "properties": {}},
            },
        })
    for name, info in _mcp_tools.items():
        schemas.append({
            "type": "function",
            "function": {
                "name": name,
                "description": info.get("description", ""),
                "parameters": info.get("schema", {"type": "object", "properties": {}}),
            },
        })
    return schemas[:MAX_ACTIVE_TOOLS]
