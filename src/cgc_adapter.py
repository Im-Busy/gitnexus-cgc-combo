"""Index source snapshots and read caller evidence with CodeGraphContext."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
import json
import logging
import posixpath
import re
import sys
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from .git_snapshot import ImpactError


PROJECTION = """
    n.name AS name, n.path AS path, n.line_number AS start_line,
    n.end_line AS end_line, n.occurrence_index AS occurrence,
    n.class_context AS owner, n.is_synthetic AS synthetic
"""
MAX_QUERY_CHARS = 8_192
MAX_QUERY_ROWS = 1_000
MAX_QUERY_BYTES = 1_000_000
MAX_CHAIN_STEPS = 10_000
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
_LIMIT_RE = re.compile(r"\bLIMIT\s+(\d+)\s*(?:;)?\s*$", re.IGNORECASE)


async def _index(db: Path, roots: list[Path]) -> list[dict]:
    from codegraphcontext.core.database_relate import RelateDBManager
    from codegraphcontext.core.jobs import JobManager, JobStatus
    from codegraphcontext.tools.graph_builder import GraphBuilder

    manager = RelateDBManager(str(db))
    jobs = JobManager()
    summaries = []
    try:
        builder = GraphBuilder(manager, jobs, asyncio.get_running_loop())
        for root in roots:
            expected = {p.as_posix() for p in root.rglob("*") if p.is_file()}
            if not expected:
                summaries.append({"indexed_files": 0, "missing_files": [], "parse_failures": [],
                                  "unresolved_calls": 0, "unresolved_examples": []})
                continue
            job_id = jobs.create_job(str(root))
            await builder.build_graph_from_path_async(root, job_id=job_id)
            job = jobs.get_job(job_id)
            summary = builder.last_index_summary
            if job.status != JobStatus.COMPLETED or not summary:
                raise ImpactError(f"CGC indexing failed: {job.errors or job.status.value}")
            with manager.get_read_driver().session() as session:
                rows = session.run(
                    "MATCH (f:File) WHERE f.path STARTS WITH $prefix RETURN f.path AS path",
                    prefix=root.as_posix() + "/",
                ).data()
            actual = {row["path"] for row in rows}
            unresolved = builder.last_call_resolution_diagnostics
            examples = []
            for row in unresolved:
                path = row.get("caller_file_path")
                if path and Path(path).is_relative_to(root):
                    examples.append({
                        "path": Path(path).relative_to(root).as_posix(),
                        "line": row.get("line_number"),
                        "name": str(row.get("full_call_name") or "")[:200],
                        "reason": row.get("reason"),
                    })
                if len(examples) == 20:
                    break
            summaries.append({
                "indexed_files": len(expected & actual),
                "missing_files": sorted(Path(p).relative_to(root).as_posix() for p in expected - actual),
                "parse_failures": [
                    Path(row["path"]).relative_to(root).as_posix()
                    for row in summary.get("failed_file_details", [])
                ],
                "unresolved_calls": len(unresolved),
                "unresolved_examples": examples,
            })
        return summaries
    finally:
        manager.close_driver()


def open_read(path: Path):
    from codegraphcontext.core.database_relate import RelateDBManager

    return RelateDBManager(str(path), read_only=True)


def export_snapshot(graph: Path, root: Path, target: Path) -> None:
    from codegraphcontext.core.cgc_bundle import CGCBundle

    manager = open_read(graph)
    try:
        ok, message = CGCBundle(manager).export_to_bundle(target, repo_path=root, include_stats=False)
        if not ok:
            raise ImpactError(message)
    finally:
        manager.close_driver()


def import_snapshots(graph: Path, sources: list[tuple[Path, Path]]) -> None:
    from codegraphcontext.core.cgc_bundle import CGCBundle
    from codegraphcontext.core.database_relate import RelateDBManager

    expected = {"README.md", "metadata.json", "schema.json", "nodes.jsonl", "edges.jsonl",
                "manifest.json"}
    manager = RelateDBManager(str(graph))
    try:
        bundle = CGCBundle(manager)
        for source, root in sources:
            with ZipFile(source) as archive:
                entries = archive.infolist()
                if (len(entries) != len(expected)
                        or set(archive.namelist()) != expected
                        or sum(item.file_size for item in entries) > MAX_BUNDLE_BYTES):
                    raise ImpactError("Snapshot bundle has an invalid manifest or payload layout.")
            ok, message = bundle.verify_bundle(source)
            if not ok:
                raise ImpactError(message)
            # CGC appends the repository slug (before or after) to this base.
            ok, message = bundle.import_from_bundle(source, destination_root=root.parent)
            if not ok:
                raise ImpactError(message)
            with manager.get_read_driver().session() as session:
                rows = session.run(
                    "MATCH (f:File) WHERE f.path STARTS WITH $prefix RETURN f.path AS path",
                    prefix=root.as_posix() + "/",
                ).data()
            if not rows:
                raise ImpactError(f"No files were restored under the {root.name} snapshot root.")
    finally:
        manager.close_driver()


def symbols(session, path: str, limit: int) -> list[dict]:
    return session.run(
        f"MATCH (n:Function {{path: $path}}) WHERE n.name <> '<module>' "
        f"RETURN {PROJECTION} ORDER BY start_line, name, occurrence LIMIT $limit",
        path=path, limit=limit,
    ).data()


def find_symbols(session, prefix: str, query: str, *, exact: bool,
                 path: str | None, line: int | None, limit: int,
                 content: bool = False, occurrence: int | None = None) -> list[dict]:
    """Find functions in one snapshot with deterministic ordering."""
    if exact:
        predicate = "n.name = $query"
    elif content:
        predicate = "(toLower(n.source) CONTAINS $query OR toLower(n.docstring) CONTAINS $query)"
    else:
        predicate = "toLower(n.name) CONTAINS $query"
    return session.run(
        f"""
        MATCH (n:Function)
        WHERE n.path STARTS WITH $prefix AND n.name <> '<module>' AND {predicate}
              AND ($path IS NULL OR n.path = $path)
              AND ($line IS NULL OR n.line_number = $line)
              AND ($occurrence IS NULL OR coalesce(n.occurrence_index, 0) = $occurrence)
        RETURN {PROJECTION} ORDER BY path, start_line, name, occurrence LIMIT $limit
        """,
        {"prefix": prefix, "query": query if exact else query.lower(),
         "path": path, "line": line, "limit": limit, "occurrence": occurrence},
    ).data()


def review_symbols(session, prefix: str, mode: str, limit: int) -> list[dict]:
    """Rank functions by complexity or list functions without indexed callers."""
    if mode == "complexity":
        extra = "AND n.cyclomatic_complexity IS NOT NULL"
        order = "complexity DESC, path, start_line, name, occurrence"
    else:
        extra = """
            AND NOT n.name STARTS WITH 'test_'
            AND NOT n.name STARTS WITH '__'
            AND NOT toLower(n.name) IN ['main', 'setup', 'teardown']
            AND NOT EXISTS {
                MATCH (caller)-[:CALLS|HEURISTIC_CALLS]->(n)
                WHERE caller.path STARTS WITH $prefix
            }
        """
        order = "path, start_line, name, occurrence"
    return session.run(
        f"""
        MATCH (n:Function)
        WHERE n.path STARTS WITH $prefix AND n.name <> '<module>' {extra}
        RETURN {PROJECTION}, n.cyclomatic_complexity AS complexity
        ORDER BY {order} LIMIT $limit
        """,
        prefix=prefix, limit=limit,
    ).data()


def call_chains(session, prefix: str, start: str, end: str, *, depth: int,
                start_path: str | None, end_path: str | None, limit: int) -> dict:
    """Return bounded CGC call chains with explicit ambiguity and truncation."""
    starts = find_symbols(session, prefix, start, exact=True, path=start_path, line=None, limit=2)
    ends = find_symbols(session, prefix, end, exact=True, path=end_path, line=None, limit=2)
    result = {
        "chains": [],
        "ambiguous_start": len(starts) > 1,
        "ambiguous_end": len(ends) > 1,
        "missing_start": not starts,
        "missing_end": not ends,
        "truncated": False,
    }
    if len(starts) != 1 or len(ends) != 1:
        return result

    def identity(node):
        return node["path"], node["name"], node["start_line"], node["occurrence"] or 0

    start_key = identity(starts[0])
    queue = deque([([ends[0]], {identity(ends[0])})])
    budget = MAX_CHAIN_STEPS
    while queue:
        nodes, visited = queue.popleft()
        target = nodes[-1]
        if identity(target) == start_key:
            if len(result["chains"]) == limit:
                result["truncated"] = True
                break
            result["chains"].append({
                "chain_length": len(nodes) - 1,
                "function_chain": nodes[::-1],
            })
        elif len(nodes) <= depth:
            rows, cut = callers(session, target, prefix, budget)
            budget -= len(rows)
            result["truncated"] |= cut
            for caller in {identity(row): row for row in rows}.values():
                key = identity(caller)
                if key not in visited:
                    queue.append(([*nodes, caller], visited | {key}))
    return result


def imports(session, prefix: str, module: str, limit: int) -> list[dict]:
    """Find files importing a module or source path."""
    return session.run(
        """
        MATCH (f:File)-[r:IMPORTS]->(m:Module)
        WHERE f.path STARTS WITH $prefix AND toLower(m.name) CONTAINS toLower($module)
        RETURN f.path AS path, f.language AS language,
               m.name AS module, r.imported_name AS imported_name,
               r.alias AS alias, r.line_number AS line
        ORDER BY path, line, module, imported_name LIMIT $limit
        """,
        prefix=prefix, module=module, limit=limit,
    ).data()


def hierarchy(session, prefix: str, name: str, path: str | None, limit: int) -> tuple[list[dict], bool]:
    """Return direct parents and subclasses for matching class declarations."""
    rows = session.run(
        """
        MATCH (c:Class {name: $name})
        WHERE c.path STARTS WITH $prefix AND ($path IS NULL OR c.path = $path)
        RETURN DISTINCT c.name AS name, c.path AS path, c.line_number AS line
        ORDER BY path, line LIMIT $limit
        """,
        prefix=prefix, name=name, path=path, limit=limit + 1,
    ).data()
    truncated = len(rows) > limit
    rows = rows[:limit]
    budget = MAX_QUERY_ROWS
    for row in rows:
        for key, pattern in (
            ("parents", "(c)-[:INHERITS]->(other:Class)"),
            ("children", "(c)<-[:INHERITS]-(other:Class)"),
        ):
            related = session.run(
                f"""
                MATCH {pattern}
                WHERE c.name = $name AND c.path = $path AND c.line_number = $line
                  AND other.path STARTS WITH $prefix
                RETURN DISTINCT other.name AS name, other.path AS path,
                                other.line_number AS line ORDER BY path, line, name LIMIT $limit
                """,
                {**row, "prefix": prefix, "limit": budget + 1},
            ).data()
            truncated |= len(related) > budget
            row[key] = related[:budget]
            budget -= len(row[key])
    return rows, truncated


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    properties = getattr(value, "get_properties", None)
    if properties is not None:
        return _plain(properties())
    if hasattr(value, "start_node") and hasattr(value, "end_node"):
        return {"start": _plain(value.start_node), "end": _plain(value.end_node),
                "type": getattr(value, "type", None)}
    return str(value)[:2_000]


def validate_query(query: str) -> str:
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
        raise ImpactError(f"Query must contain 1 to {MAX_QUERY_CHARS} characters.")
    query = query.strip().removesuffix(";").rstrip()
    from codegraphcontext.utils.cypher_readonly import is_read_only_cypher

    if not is_read_only_cypher(query):
        raise ImpactError("Only read-only Cypher queries are supported.")
    match = _LIMIT_RE.search(query)
    if not match or not 1 <= int(match.group(1)) <= MAX_QUERY_ROWS:
        raise ImpactError(f"Add a final LIMIT from 1 to {MAX_QUERY_ROWS}.")
    return query


def read_query(session, query: str, params: dict[str, str]) -> dict:
    """Execute validated Cypher and bound the serialized response."""
    try:
        result = session.run(query, params)
    except (RuntimeError, ValueError) as exc:
        raise ImpactError(f"Cypher query failed: {exc}") from exc
    rows = []
    used = 0
    truncated = False
    for record in result:
        row = _plain(dict(record))
        encoded = json.dumps(row, ensure_ascii=True, separators=(",", ":"))
        if len(rows) == MAX_QUERY_ROWS or used + len(encoded) > MAX_QUERY_BYTES:
            truncated = True
            break
        rows.append(row)
        used += len(encoded)
    return {"rows": rows, "returned": len(rows), "truncated": truncated,
            "result_bytes": used}


def callers(session, target: dict, prefix: str, limit: int) -> tuple[list[dict], bool]:
    javascript = Path(target["path"]).suffix in {".ts", ".js"}
    restriction = (
        "t.path STARTS WITH $prefix" if javascript else
        "t.path = $path AND t.line_number = $line AND coalesce(t.occurrence_index, 0) = $occ"
    )
    rows = session.run(
        f"""
        MATCH (n:Function)-[r:CALLS|HEURISTIC_CALLS]->(t:Function {{name: $name}})
        WHERE {restriction} AND n.path STARTS WITH $prefix
        RETURN {PROJECTION}, type(r) AS relation, r.line_number AS call_line,
               r.resolution_tier AS resolution_tier, r.confidence AS confidence,
               t.path AS destination, t.line_number AS destination_line,
               t.occurrence_index AS destination_occurrence, r.full_call_name AS call_name
        ORDER BY path, start_line, name, occurrence, call_line, destination, destination_line
        LIMIT $limit
        """,
        path=target["path"], name=target["name"], line=target["start_line"],
        occ=target["occurrence"] or 0, prefix=prefix, limit=limit + 1,
    ).data()
    truncated = len(rows) > limit
    rows = rows[:limit]
    if not javascript:
        return rows, truncated

    candidates = session.run(
        "MATCH (f:Function {path: $path, name: $name}) RETURN f.line_number AS line LIMIT 2",
        path=target["path"], name=target["name"],
    ).data()
    unique_at_destination = len(candidates) == 1
    filtered = []
    seen = set()
    bindings = {}
    for row in rows:
        exact = (row["destination"], row["destination_line"], row["destination_occurrence"] or 0) == (
            target["path"], target["start_line"], target["occurrence"] or 0,
        )
        name = re.fullmatch(r"([\w$]+)(?:\([^)]*\))?", row["call_name"] or "")
        binding = None
        if name:
            binding_key = row["path"], name[1]
            if binding_key not in bindings:
                bindings[binding_key] = _relative_binding(session, *binding_key)
            binding = bindings[binding_key]
        if binding is not None:
            if binding != (target["path"], target["name"]) or not unique_at_destination:
                continue
            if not exact:
                row.update(relation="IMPORT_BINDING", confidence=None, resolution_tier=None)
        elif not exact or (name and row["path"] != target["path"] and row["resolution_tier"] == 6):
            continue
        key = (row["path"], row["name"], row["start_line"], row["occurrence"], row["call_line"])
        if key not in seen:
            seen.add(key)
            filtered.append(row)
    return filtered, truncated


def callees(session, source: dict, prefix: str, limit: int) -> tuple[list[dict], bool]:
    rows = session.run(
        f"""
        MATCH (s:Function {{name: $name}})-[r:CALLS|HEURISTIC_CALLS]->(n:Function)
        WHERE s.path = $path AND s.line_number = $line AND n.path STARTS WITH $prefix
          AND coalesce(s.occurrence_index, 0) = $occ
        RETURN {PROJECTION}, type(r) AS relation, r.line_number AS call_line,
               r.resolution_tier AS resolution_tier, r.confidence AS confidence,
               r.full_call_name AS call_name
        ORDER BY call_line, path, start_line, name, occurrence
        LIMIT $limit
        """,
        name=source["name"], path=source["path"], line=source["start_line"],
        occ=source["occurrence"] or 0, prefix=prefix, limit=limit + 1,
    ).data()
    if Path(source["path"]).suffix not in {".js", ".ts"}:
        return rows[:limit], len(rows) > limit
    corrected = []
    for row in rows[:limit]:
        name = re.fullmatch(r"([\w$]+)(?:\([^)]*\))?", row["call_name"] or "")
        binding = _relative_binding(session, source["path"], name[1]) if name else None
        if binding is None:
            if not (name and row["path"] != source["path"] and row["resolution_tier"] == 6):
                corrected.append(row)
            continue
        path, imported = binding
        if not path.startswith(prefix):
            continue
        matches = find_symbols(session, prefix, imported, exact=True, path=path, line=None, limit=2)
        if len(matches) == 1:
            target = matches[0]
            if (row["path"], row["name"]) != binding:
                row = {**row, **target, "relation": "IMPORT_BINDING",
                       "confidence": None, "resolution_tier": None}
            corrected.append(row)
    return corrected, len(rows) > limit


def _relative_binding(session, path: str, local: str) -> tuple[str, str] | None:
    # CGC 0.6.15 can resolve a bare ES-module call to an unrelated namesake.
    rows = session.run(
        """
        MATCH (:File {path: $path})-[r:IMPORTS]->(m:Module)
        WHERE m.name STARTS WITH '.'
          AND (r.alias = $local OR (coalesce(r.alias, '') = '' AND r.imported_name = $local))
        RETURN DISTINCT m.name AS module, r.imported_name AS imported LIMIT 2
        """, path=path, local=local,
    ).data()
    if not rows:
        return None
    if len(rows) != 1:
        return "", ""
    row = rows[0]
    stem = posixpath.normpath(posixpath.join(posixpath.dirname(path), row["module"]))
    suffix = posixpath.splitext(stem)[1]
    if suffix == ".ts":
        candidates = [stem]
    elif suffix == ".js":
        candidates = [stem, stem[:-3] + ".ts"]
    else:
        candidates = [stem + ".ts", stem + ".js", stem + "/index.ts", stem + "/index.js"]
    files = session.run(
        "MATCH (f:File) WHERE f.path IN $candidates RETURN DISTINCT f.path AS path LIMIT 2",
        candidates=candidates,
    ).data()
    return (files[0]["path"], row["imported"]) if len(files) == 1 else ("", "")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        print(json.dumps(asyncio.run(_index(Path(sys.argv[1]), [Path(p) for p in sys.argv[2:]]))))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
