"""Minimal stdio MCP surface for combo-impact."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import anyio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
import mcp.types as types

from .git_snapshot import ImpactError, SCOPES
from .impact_service import ImpactService


def _tools() -> list[types.Tool]:
    selection = {
        "scope": {"type": "string", "enum": list(SCOPES), "default": "all"},
        "base": {"type": "string", "description": "Base ref for compare scope"},
    }
    depth = {"type": "integer", "minimum": 1, "maximum": 8, "default": 3}
    path = {"type": "string", "description": "Repository-relative source path"}
    limit = {"type": "integer", "minimum": 1, "maximum": 100, "default": 25}
    return [
        types.Tool(
            name="combo_refresh",
            description="Rebuild the CGC graph for a repository and record its source generation.",
            input_schema={"type": "object", "properties": selection, "additionalProperties": False},
            annotations=types.ToolAnnotations(open_world_hint=True, destructive_hint=False),
        ),
        types.Tool(
            name="combo_status",
            description="Read the last published generation, its coverage, and freshness.",
            input_schema={"type": "object", "properties": selection, "additionalProperties": False},
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_impact",
            description="Map a refreshed Git comparison to bounded upstream callers.",
            input_schema={
                "type": "object",
                "properties": {
                    **selection,
                    "depth": depth,
                },
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_search",
            description="Find functions by name or content in the indexed after snapshot.",
            input_schema={
                "type": "object",
                "properties": {
                    **selection, "query": {"type": "string"}, "path": path,
                    "limit": limit, "content": {"type": "boolean", "default": False},
                    "process": {"type": "boolean", "default": False},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_context",
            description="Inspect upstream callers of an exact indexed function.",
            input_schema={
                "type": "object",
                "properties": {
                    **selection, "name": {"type": "string"}, "path": path, "depth": depth,
                    "line": {"type": "integer", "minimum": 1},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_trace",
            description="Expand static calls from an explicit entry function.",
            input_schema={
                "type": "object",
                "properties": {**selection, "name": {"type": "string"},
                               "path": path, "depth": depth, "limit": limit,
                               "line": {"type": "integer", "minimum": 1},
                               "occurrence": {"type": "integer", "minimum": 0},
                               "generation": {"type": "string"}},
                "required": ["name"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_review",
            description="List function complexity scores or static unused-function candidates.",
            input_schema={
                "type": "object",
                "properties": {**selection, "mode": {"enum": ["complexity", "unused"]}, "limit": limit},
                "required": ["mode"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_chain",
            description="Find bounded caller-to-callee chains between indexed functions.",
            input_schema={
                "type": "object",
                "properties": {
                    **selection, "start": {"type": "string"}, "end": {"type": "string"},
                    "start_path": path, "end_path": path, "depth": depth,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "required": ["start", "end"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_imports",
            description="Find indexed files that import a module or relative source path.",
            input_schema={
                "type": "object",
                "properties": {
                    **selection, "module": {"type": "string"}, "limit": limit,
                },
                "required": ["module"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_hierarchy",
            description="Find indexed parent and child classes by name.",
            input_schema={
                "type": "object",
                "properties": {
                    **selection, "name": {"type": "string"}, "path": path, "limit": limit,
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
        types.Tool(
            name="combo_query",
            description=(
                "Run read-only Cypher against both snapshots. Include a final LIMIT from "
                "1 to 1000 and use $before_prefix or $after_prefix to filter file paths."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **selection, "statement": {"type": "string"},
                },
                "required": ["statement"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(open_world_hint=False, read_only_hint=True),
        ),
    ]


async def run_server(service: ImpactService, name: str) -> int:
    from functools import partial

    tools = {tool.name: tool for tool in _tools()}

    async def list_tools(
        _context: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(tools.values()))

    async def call_tool(
        _context: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = params.arguments or {}
        scope = arguments.get("scope", "all")
        base = arguments.get("base")
        try:
            tool = tools.get(params.name)
            if tool is None:
                raise ImpactError(f"Unknown tool: {params.name}")
            schema = tool.input_schema
            if (arguments.keys() - schema["properties"].keys()
                    or set(schema.get("required", [])) - arguments.keys()
                    or not isinstance(scope, str)
                    or (base is not None and not isinstance(base, str))):
                raise ImpactError("Invalid comparison arguments.")
            if params.name == "combo_refresh":
                result = await anyio.to_thread.run_sync(service.refresh, scope, base)
            elif params.name == "combo_status":
                result = await anyio.to_thread.run_sync(service.status, scope, base)
            elif params.name == "combo_impact":
                result = await anyio.to_thread.run_sync(service.impact, arguments.get("depth", 3), scope, base)
            elif params.name == "combo_search":
                process = arguments.get("process", False)
                if type(process) is not bool or (process and (arguments.get("path") or arguments.get("content"))):
                    raise ImpactError("Invalid process search arguments.")
                search = partial(service.process_search if process else service.search,
                                 arguments["query"], scope=scope, base=base,
                                 limit=arguments.get("limit", 25))
                if not process:
                    search = partial(search, path=arguments.get("path"), content=arguments.get("content", False))
                result = await anyio.to_thread.run_sync(search)
            elif params.name == "combo_trace":
                result = await anyio.to_thread.run_sync(partial(
                    service.trace, arguments["name"], scope=scope, base=base,
                    path=arguments.get("path"), depth=arguments.get("depth", 3),
                    limit=arguments.get("limit", 25), line=arguments.get("line"),
                    occurrence=arguments.get("occurrence"),
                    generation=arguments.get("generation"),
                ))
            elif params.name == "combo_review":
                result = await anyio.to_thread.run_sync(partial(
                    service.review, arguments["mode"], scope=scope, base=base,
                    limit=arguments.get("limit", 25),
                ))
            elif params.name == "combo_chain":
                result = await anyio.to_thread.run_sync(partial(
                    service.call_chain, arguments["start"], arguments["end"],
                    scope=scope, base=base, start_path=arguments.get("start_path"),
                    end_path=arguments.get("end_path"), depth=arguments.get("depth", 5),
                    limit=arguments.get("limit", 10),
                ))
            elif params.name == "combo_imports":
                result = await anyio.to_thread.run_sync(partial(
                    service.imports, arguments["module"], scope=scope, base=base,
                    limit=arguments.get("limit", 25),
                ))
            elif params.name == "combo_hierarchy":
                result = await anyio.to_thread.run_sync(partial(
                    service.hierarchy, arguments["name"], scope=scope, base=base,
                    path=arguments.get("path"), limit=arguments.get("limit", 25),
                ))
            elif params.name == "combo_query":
                result = await anyio.to_thread.run_sync(partial(
                    service.query, arguments["statement"], scope=scope, base=base,
                ))
            else:
                result = await anyio.to_thread.run_sync(partial(
                    service.context, arguments["name"], scope=scope, base=base,
                    path=arguments.get("path"), line=arguments.get("line"),
                    depth=arguments.get("depth", 3),
                ))
        except (ImpactError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            result = {"status": "blocked", "error": str(exc)}
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(result, sort_keys=True))],
                is_error=True,
            )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, sort_keys=True))],
            structured_content=result,
        )

    server = Server(
        name,
        version="0.1.0",
        instructions="Refresh the repository before relying on a new generation.",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )
    return 0
