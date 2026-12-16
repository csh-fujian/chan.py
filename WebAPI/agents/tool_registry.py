# -*- coding: utf-8 -*-
"""
统一工具注册表（ToolRegistry），支持本地工具与未来 MCP 工具平滑接入。

设计思路：
1. 每个工具用 ``ToolEntry(name, schema, handler, min_role, source, is_skill_tool)`` 描述；
2. 本地内置工具、Skill 专用数据工具与未来外部 MCP 工具均注册到同一个 ``ToolRegistry``，
   ``runner`` 通过注册表分派执行与角色门控，无需散落维护多份字典；
3. ``register_mcp_tools(server_name, tool_defs, executor)`` 为后续接入 MCP Server
   预留标准扩展入口：统一前缀或原名登记，按 ``min_role`` 管控。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class ToolEntry:
    """单个可执行工具的完整元信息与处理器。"""

    name: str
    schema: dict[str, Any]
    handler: Callable[..., Any]
    min_role: str = "viewer"
    source: str = "builtin"  # "builtin" | "skill" | f"mcp:{server}"
    is_skill_tool: bool = False


class ToolRegistry:
    """进程内可扩展工具注册中心（线程安全按注册顺序维护）。"""

    def __init__(self) -> None:
        self._entries: dict[str, ToolEntry] = {}

    def register(
        self,
        name: str,
        schema: dict[str, Any],
        handler: Callable[..., Any],
        *,
        min_role: str = "viewer",
        source: str = "builtin",
        is_skill_tool: bool = False,
    ) -> None:
        self._entries[name] = ToolEntry(
            name=name,
            schema=schema,
            handler=handler,
            min_role=min_role,
            source=source,
            is_skill_tool=is_skill_tool,
        )

    def register_mcp_tools(
        self,
        server_name: str,
        tool_defs: list[dict[str, Any]],
        executor: Callable[[str, dict[str, Any]], Any],
        *,
        min_role: str = "trader",
    ) -> list[str]:
        """将外部 MCP Server 暴露的 tools（JSON Schema）批量挂载进统一注册表。

        每个工具名按 ``mcp.<server_name>.<tool_name>`` 规范化登记（若已带 ``mcp.`` 前缀则保留），
        供大模型通过标准 function-calling 直接调用。
        """
        registered: list[str] = []
        for item in tool_defs:
            raw_name = str(item.get("name") or "").strip()
            if not raw_name:
                continue
            full_name = raw_name if raw_name.startswith("mcp.") else f"mcp.{server_name}.{raw_name}"
            params = item.get("inputSchema") or item.get("parameters") or {
                "type": "object",
                "properties": {},
                "required": [],
            }
            schema = {
                "type": "function",
                "function": {
                    "name": full_name,
                    "description": str(item.get("description") or f"MCP 工具 ({server_name}:{raw_name})"),
                    "parameters": params,
                },
            }

            def _make_handler(tname: str) -> Callable[..., Any]:
                def _call(**kwargs: Any) -> Any:
                    return executor(tname, kwargs)

                return _call

            self.register(
                full_name,
                schema,
                _make_handler(raw_name),
                min_role=min_role,
                source=f"mcp:{server_name}",
                is_skill_tool=True,
            )
            registered.append(full_name)
        return registered

    def get(self, name: str) -> Optional[ToolEntry]:
        return self._entries.get(name)

    def has(self, name: str) -> bool:
        return name in self._entries

    def list_names(self, *, source: Optional[str] = None, include_skill_tools: bool = True) -> list[str]:
        out: list[str] = []
        for name, entry in self._entries.items():
            if source is not None and entry.source != source:
                continue
            if not include_skill_tools and entry.is_skill_tool:
                continue
            out.append(name)
        return out

    def list_skill_tool_names(self) -> list[str]:
        """返回启用 Skills / MCP 扩展模式时动态对 Agent 开放的工具名列表。"""
        return [
            name
            for name, entry in self._entries.items()
            if entry.is_skill_tool or entry.source.startswith("mcp:")
        ]

    def schema_for(self, name: str) -> Optional[dict[str, Any]]:
        entry = self._entries.get(name)
        return entry.schema if entry else None

    def min_role_for(self, name: str, default: str = "viewer") -> str:
        entry = self._entries.get(name)
        return entry.min_role if entry else default

    def unregister_source(self, source: str) -> int:
        to_remove = [k for k, v in self._entries.items() if v.source == source]
        for k in to_remove:
            self._entries.pop(k, None)
        return len(to_remove)


default_registry = ToolRegistry()
