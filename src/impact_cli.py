"""Command-line and MCP entry points for combo-impact."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from .git_snapshot import ImpactError, SCOPES
from .impact_service import ImpactService


def _service(args: argparse.Namespace) -> ImpactService:
    return ImpactService(args.repo, args.state_dir)


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="combo-impact",
        description="CGC-backed Git change impact analysis",
    )
    parser.add_argument("--repo", default=".", help="Repository to index or inspect")
    parser.add_argument(
        "--state-dir",
        default=None,
        help="State directory containing the Relate graph and source generation",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    refresh = subparsers.add_parser("refresh", help="Build a CGC graph for a Git comparison")
    status = subparsers.add_parser("status", help="Check the published generation")
    watch = subparsers.add_parser("watch", help="Refresh when the Git comparison changes")
    watch.add_argument("--interval", type=float, default=2, help="Polling interval in seconds")
    export = subparsers.add_parser("snapshot-export", help="Export the current comparison graph")
    export.add_argument("destination", type=Path)
    restore = subparsers.add_parser("snapshot-import", help="Restore a matching comparison graph")
    restore.add_argument("source", type=Path)
    impact = subparsers.add_parser("impact", help="Map source changes to callers")
    search = subparsers.add_parser("search", help="Find functions by name or content")
    context = subparsers.add_parser("context", help="Inspect callers of an indexed function")
    trace = subparsers.add_parser("trace", help="Expand static calls from an entry function")
    review = subparsers.add_parser("review", help="Inspect complexity or unused-function candidates")
    chains = subparsers.add_parser("chain", help="Find bounded call chains between functions")
    imports = subparsers.add_parser("imports", help="Find files importing a module or source path")
    hierarchy = subparsers.add_parser("hierarchy", help="Inspect indexed class inheritance")
    query = subparsers.add_parser("query", help="Run bounded read-only Cypher against the CGC graph")
    rename = subparsers.add_parser("rename-preview", help="Preview verified TypeScript identifier edits")
    rename.add_argument("path", help="Repository-relative .ts file")
    rename.add_argument("line", type=int)
    rename.add_argument("column", type=int, help="One-based UTF-16 column")
    rename.add_argument("name", help="Replacement identifier")
    rename.add_argument("--typescript", type=Path, required=True, help="Absolute TypeScript 5.9.3 package path")
    for command in (refresh, status, watch, export, restore, impact, search, context, trace,
                    review, chains, imports, hierarchy, query):
        command.add_argument("--scope", choices=SCOPES, default="all")
        command.add_argument("--base", help="Base ref for compare scope")
    for command in (search, context):
        command.add_argument("--path", help="Repository-relative source path")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=25)
    search.add_argument("--content", action="store_true", help="Match source or docstring text")
    search.add_argument("--process", action="store_true", help="Rank functions leading to matching code")
    context.add_argument("name")
    context.add_argument("--line", type=int)
    context.add_argument("--depth", type=int, default=3, help="Maximum upstream caller depth")
    trace.add_argument("name")
    trace.add_argument("--path")
    trace.add_argument("--line", type=int)
    trace.add_argument("--occurrence", type=int)
    trace.add_argument("--generation")
    trace.add_argument("--depth", type=int, default=3)
    trace.add_argument("--limit", type=int, default=25)
    review.add_argument("mode", choices=("complexity", "unused"))
    review.add_argument("--limit", type=int, default=25)
    chains.add_argument("start")
    chains.add_argument("end")
    chains.add_argument("--start-path")
    chains.add_argument("--end-path")
    chains.add_argument("--depth", type=int, default=5)
    chains.add_argument("--limit", type=int, default=10)
    imports.add_argument("module")
    imports.add_argument("--limit", type=int, default=25)
    hierarchy.add_argument("name")
    hierarchy.add_argument("--path")
    hierarchy.add_argument("--limit", type=int, default=25)
    query.add_argument("statement")
    impact.add_argument("--depth", type=int, default=3, help="Maximum upstream caller depth")
    mcp = subparsers.add_parser("mcp", help="Run the stdio MCP server")
    mcp.add_argument("--name", default="combo-impact", help="MCP server name")
    for name in ("register", "unregister"):
        host = subparsers.add_parser(name, help=f"{name.title()} the server in an OpenCode v2 config")
        host.add_argument("config", type=Path)
        host.add_argument("--executable", type=Path, required=True)
        host.add_argument("--apply", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        service = _service(args)
        if args.command == "mcp":
            from .impact_mcp import run_server

            return asyncio.run(run_server(service, args.name))
        if args.command in ("register", "unregister"):
            from .host_setup import registration

            result = registration(args.config.absolute(), service.repo, args.executable,
                                  service.state_dir, remove=args.command == "unregister", apply=args.apply)
        elif args.command == "refresh":
            result = service.refresh(args.scope, args.base)
        elif args.command == "status":
            result = service.status(args.scope, args.base)
        elif args.command == "snapshot-export":
            result = service.export_snapshot(args.destination, args.scope, args.base)
        elif args.command == "snapshot-import":
            result = service.import_snapshot(args.source, args.scope, args.base)
        elif args.command == "watch":
            try:
                for event in service.watch(args.scope, args.base, interval=args.interval):
                    print(json.dumps(event, sort_keys=True), flush=True)
            except KeyboardInterrupt:
                return 0
        elif args.command == "search":
            if args.process:
                if args.path or args.content:
                    raise ImpactError("Process search already searches names and content across the snapshot.")
                result = service.process_search(args.query, scope=args.scope, base=args.base, limit=args.limit)
            else:
                result = service.search(args.query, scope=args.scope, base=args.base,
                                        path=args.path, limit=args.limit, content=args.content)
        elif args.command == "context":
            result = service.context(args.name, scope=args.scope, base=args.base,
                                     path=args.path, line=args.line, depth=args.depth)
        elif args.command == "trace":
            result = service.trace(args.name, scope=args.scope, base=args.base,
                                   path=args.path, depth=args.depth, limit=args.limit,
                                   line=args.line, occurrence=args.occurrence, generation=args.generation)
        elif args.command == "review":
            result = service.review(args.mode, scope=args.scope, base=args.base, limit=args.limit)
        elif args.command == "chain":
            result = service.call_chain(
                args.start, args.end, scope=args.scope, base=args.base,
                start_path=args.start_path, end_path=args.end_path,
                depth=args.depth, limit=args.limit,
            )
        elif args.command == "imports":
            result = service.imports(args.module, scope=args.scope, base=args.base, limit=args.limit)
        elif args.command == "hierarchy":
            result = service.hierarchy(args.name, scope=args.scope, base=args.base,
                                       path=args.path, limit=args.limit)
        elif args.command == "query":
            result = service.query(args.statement, scope=args.scope, base=args.base)
        elif args.command == "rename-preview":
            result = service.rename_preview(args.path, args.line, args.column, args.name, args.typescript)
        else:
            result = service.impact(args.depth, args.scope, args.base)
    except (ImpactError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        error = {"status": "blocked", "error": str(exc)}
        if args.command == "mcp":
            print(json.dumps(error), file=sys.stderr)
        else:
            _print(error)
        return 1
    _print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
