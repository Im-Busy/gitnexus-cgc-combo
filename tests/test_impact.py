import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from src.git_snapshot import ImpactError, comparison
from src.impact_service import ImpactService, _ranges


def git(root, *args):
    return subprocess.check_output(
        ["git", "-C", str(root), *args], stderr=subprocess.PIPE,
    ).decode("utf-8").strip()


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def commit(root, message="Fixture"):
    git(root, "add", "--all")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "core.hooksPath=.git/no-hooks", "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "fixture with spaces"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    return root


def python_fixture(repo):
    write(repo, "target.py", "def target():\n    return 1\n")
    write(repo, "middle.py", "from target import target as selected\n\ndef middle():\n    return selected()\n")
    write(repo, "entry.py", "from middle import middle\n\ndef entry():\n    return middle()\n")
    write(repo, "decoy.py", "def target():\n    return 8\n\ndef decoy():\n    return target()\n")
    return commit(repo)


def edge_set(result):
    return {
        (finding["side"], finding["symbol"]["path"], edge["depth"],
         edge["caller"]["name"], edge["callee"]["name"])
        for finding in result["findings"]
        for edge in finding["callers"]
    }


def invoke(repo, *args):
    result = subprocess.run(
        [sys.executable, "-m", "src.impact_cli", "--repo", str(repo), *args],
        capture_output=True, encoding="utf-8", timeout=180,
    )
    return result.returncode, json.loads(result.stdout)


def test_python_alias_and_same_name_decoy(repo):
    python_fixture(repo)
    write(repo, "target.py", "def target():\n    return 2\n")
    before = git(repo, "status", "--porcelain")
    code, generation = invoke(repo, "refresh")
    assert code == 0, generation
    code, result = invoke(repo, "impact")
    assert code == 0, result
    assert result["generation"] == generation["generation"]
    assert result["status"] == "current"
    assert result["summary"] == {"changed_files": 1, "symbol_anchors": 2, "caller_edges": 4}
    assert edge_set(result) == {
        (side, "target.py", depth, caller, callee)
        for side in ("before", "after")
        for depth, caller, callee in ((1, "middle", "target"), (2, "entry", "middle"))
    }
    for finding in result["findings"]:
        for edge in finding["callers"]:
            assert edge["call_line"] == 4
            assert edge["resolution"] == "resolved"
            assert len(edge["caller"]["source_sha256"]) == 64
    assert git(repo, "status", "--porcelain") == before


def test_imports_and_call_chain(repo):
    python_fixture(repo)
    service = ImpactService(repo)
    service.refresh()
    assert [row["module"] for row in service.imports("target")["matches"]] == ["target"]
    assert service.call_chain("entry", "target")["status"] == "ambiguous"
    assert service.call_chain("entry", "missing")["status"] == "not_found"
    chain = service.call_chain("entry", "target", end_path="target.py", depth=3)
    assert chain["status"] == "current"
    assert chain["chains"][0]["chain_length"] == 2
    assert [node["path"] for node in chain["chains"][0]["function_chain"]] == [
        "entry.py", "middle.py", "target.py",
    ]
    assert service.call_chain("entry", "target", end_path="target.py", depth=1)["chains"] == []


def test_graph_query_is_bounded_and_read_only(repo):
    python_fixture(repo)
    write(repo, "extra.py", "def added():\n    return 9\n")
    service = ImpactService(repo)
    service.refresh()
    before = service.query(
        "MATCH (f:Function) WHERE f.path STARTS WITH $before_prefix "
        "RETURN f.name AS name ORDER BY name LIMIT 20;"
    )
    after = service.query(
        "MATCH (f:Function) WHERE f.path STARTS WITH $after_prefix "
        "RETURN f.name AS name ORDER BY name LIMIT 20"
    )
    names = {row["name"] for row in before["rows"]}
    assert names >= {"entry", "middle", "target"}
    assert "added" not in names
    assert {row["name"] for row in after["rows"]} == names | {"added"}
    before_write = git(repo, "status", "--porcelain")
    with pytest.raises(ImpactError, match="read-only"):
        service.query("MATCH (f:Function) DETACH DELETE f")
    with pytest.raises(ImpactError, match="LIMIT"):
        service.query("MATCH (f:Function) RETURN f")
    with pytest.raises(ImpactError, match="LIMIT"):
        service.query("MATCH (f:Function) RETURN f LIMIT 0")
    with pytest.raises(ImpactError, match="LIMIT"):
        service.query("MATCH (f:Function) RETURN f LIMIT 1001")
    assert git(repo, "status", "--porcelain") == before_write


def test_hierarchy_reads_real_relationships(repo):
    write(repo, "family.py", "class Parent:\n    pass\n\nclass Child(Parent):\n    pass\n")
    write(repo, "unrelated.py", "class Parent:\n    pass\n")
    commit(repo)
    service = ImpactService(repo)
    service.refresh()
    parent = service.hierarchy("Parent", path="family.py")["matches"]
    assert parent == [{
        "name": "Parent", "path": "family.py", "line": 1, "parents": [],
        "children": [{"name": "Child", "path": "family.py", "line": 4}],
    }]
    child = service.hierarchy("Child")["matches"][0]
    assert child["parents"] == [{"name": "Parent", "path": "family.py", "line": 1}]
    assert child["children"] == []
    assert service.hierarchy("Parent", limit=1)["truncated"]


def test_typescript_cross_file_callers(repo):
    write(repo, "target.ts", "export function target(): number {\n  return 1;\n}\n")
    write(repo, "wrapper.ts", "import { target } from './target';\nexport function wrapper() {\n  return target();\n}\n")
    write(repo, "decoy.ts", "export function target(): number {\n  return 8;\n}\n")
    commit(repo)
    write(repo, "target.ts", "export function target(): number {\n  return 2;\n}\n")
    service = ImpactService(repo)
    service.refresh()
    result = service.impact()
    assert result["status"] == "current", result
    assert edge_set(result) == {
        (side, "target.ts", 1, "wrapper", "target") for side in ("before", "after")
    }
    assert [finding["symbol"]["end_line"] for finding in result["findings"]] == [3, 3]
    expanded = service.trace("wrapper")
    assert [step["callee"]["path"] for step in expanded["steps"]] == ["target.ts"]
    write(repo, "decoy.ts", "export function target(): number {\n  return 9;\n}\n")
    service.refresh()
    result = service.impact()
    assert all(not row["callers"] for row in result["findings"] if row["symbol"]["path"] == "decoy.ts")


def test_javascript_import_and_shadowed_parameter(repo):
    write(repo, "target.js", "export function target() {\n  return 1;\n}\n")
    write(repo, "wrapper.js", (
        "import { target } from './target.js';\n"
        "export function wrapper() {\n  return target();\n}\n"
        "export function shadowed(target) {\n  return target();\n}\n"
    ))
    commit(repo)
    write(repo, "target.js", "export function target() {\n  return 2;\n}\n")
    service = ImpactService(repo)
    service.refresh()
    result = service.impact()
    assert edge_set(result) == {
        (side, "target.js", 1, "wrapper", "target") for side in ("before", "after")
    }


def test_deleted_function_has_before_callers(repo):
    python_fixture(repo)
    (repo / "target.py").unlink()
    service = ImpactService(repo)
    service.refresh()
    result = service.impact()
    assert [(row["side"], row["symbol"]["name"]) for row in result["findings"]] == [("before", "target")]
    assert edge_set(result) == {
        ("before", "target.py", 1, "middle", "target"),
        ("before", "target.py", 2, "entry", "middle"),
    }
    assert result["changes"] == [{"old_path": "target.py", "new_path": None, "status": "D"}]


def test_git_scopes_and_exact_rename(repo):
    first = python_fixture(repo)
    write(repo, "target.py", "def target():\n    return 2\n")
    git(repo, "add", "target.py")
    write(repo, "target.py", "def target():\n    return 3\n")
    (repo / "decoy.py").rename(repo / "moved.py")
    write(repo, "untracked.py", "def fresh():\n    pass\n")
    staged_before, staged_after, staged = comparison(repo, "staged", None)
    unstaged_before, unstaged_after, unstaged = comparison(repo, "unstaged", None)
    assert b"return 1" in staged_before.files["target.py"].content
    assert b"return 2" in staged_after.files["target.py"].content == unstaged_before.files["target.py"].content
    assert b"return 3" in unstaged_after.files["target.py"].content
    assert staged == [{"old_path": "target.py", "new_path": "target.py", "status": "M"}]
    assert {"old_path": "decoy.py", "new_path": "moved.py", "status": "R100"} in unstaged
    assert {"old_path": None, "new_path": "untracked.py", "status": "A"} in unstaged
    branch_head = commit(repo, "Second snapshot")
    write(repo, "target.py", "def target():\n    return 4\n")
    before, after, _ = comparison(repo, "compare", first)
    assert before.ref == first and after.ref == branch_head
    assert b"return 3" in after.files["target.py"].content


def test_stale_generation_and_failed_refresh(repo, monkeypatch):
    python_fixture(repo)
    service = ImpactService(repo)
    with pytest.raises(ImpactError, match="No generation"):
        service.impact()
    original = service.refresh()
    write(repo, "target.py", "def target():\n    return 2\n")
    with pytest.raises(ImpactError, match="stale"):
        service.impact()

    def fail(*args):
        raise ImpactError("indexer failed")

    monkeypatch.setattr(service, "_build", fail)
    with pytest.raises(ImpactError, match="indexer failed"):
        service.refresh()
    pointer = json.loads(service.pointer.read_text(encoding="utf-8"))
    assert pointer["generation"] == original["generation"]
    assert (service.state_dir / original["generation"]).is_dir()


def test_interrupted_publication_keeps_previous_generation(repo, tmp_path):
    python_fixture(repo)
    write(repo, "target.py", "def target():\n    return 2\n")
    service = ImpactService(repo)
    original = service.refresh()["generation"]
    expected = service.impact()
    ready = tmp_path / "publish-ready"
    writer_code = """
from pathlib import Path
import sys
from time import sleep
from src.impact_service import ImpactService

service = ImpactService(sys.argv[1])
replace = Path.replace

def pause_at_commit(source, destination):
    if destination == service.pointer:
        Path(sys.argv[2]).write_text(source.stem, encoding="utf-8")
        sleep(120)
    return replace(source, destination)

Path.replace = pause_at_commit
service.refresh()
"""
    writer = subprocess.Popen([sys.executable, "-c", writer_code, str(repo), str(ready)])
    try:
        deadline = monotonic() + 90
        while not ready.is_file() and writer.poll() is None and monotonic() < deadline:
            sleep(0.05)
        assert ready.is_file(), f"writer did not reach publication (exit {writer.poll()})"
        assert invoke(repo, "status") == (0, service.status())
        assert service.status()["generation"] == original
        code, report = invoke(repo, "impact")
        assert code == 1
        assert "index is busy" in report["error"]
    finally:
        if writer.poll() is None:
            writer.kill()
        writer.wait(timeout=10)

    assert writer.returncode != 0
    assert invoke(repo, "impact") == (0, expected)
    code, receipt = invoke(repo, "refresh")
    assert code == 0, receipt
    assert receipt["generation"] != original
    assert invoke(repo, "impact") == (0, {**expected, "generation": receipt["generation"]})


def test_mcp_and_cli_result_parity(repo):
    python_fixture(repo)
    write(repo, "target.py", "def target():\n    if True:\n        return 2  # unique marker\n")
    write(repo, "family.py", "class Parent:\n    pass\n\nclass Child(Parent):\n    pass\n")
    statement = (
        "MATCH (c:Class) WHERE c.path STARTS WITH $after_prefix "
        "RETURN c.name AS name ORDER BY name LIMIT 10"
    )
    graph_operations = [
        ("combo_trace", {"name": "entry"}, ("trace", "entry")),
        ("combo_chain", {"start": "entry", "end": "target", "end_path": "target.py"},
         ("chain", "entry", "target", "--end-path", "target.py")),
        ("combo_imports", {"module": "target"}, ("imports", "target")),
        ("combo_hierarchy", {"name": "Parent"}, ("hierarchy", "Parent")),
        ("combo_query", {"statement": statement}, ("query", statement)),
    ]

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "src.impact_cli", "--repo", str(repo), "mcp"],
            env={"TREE_SITTER_LANGUAGE_PACK_CACHE_DIR": str(_grammar_cache())},
        )
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                assert {tool.name for tool in (await client.list_tools()).tools} == {
                    "combo_refresh", "combo_status", "combo_impact", "combo_search",
                    "combo_context", "combo_review", "combo_trace",
                    "combo_chain", "combo_imports", "combo_hierarchy", "combo_query",
                }
                refused = await client.call_tool("combo_impact", {"repo": str(repo.parent)})
                assert refused.is_error
                missing = await client.call_tool("combo_impact", {})
                assert missing.is_error
                status = await client.call_tool("combo_status", {})
                assert status.structured_content["status"] == "unavailable"
                refresh = await client.call_tool("combo_refresh", {})
                assert not refresh.is_error, refresh
                result = await client.call_tool("combo_impact", {"depth": 2})
                assert not result.is_error, result
                search = await client.call_tool("combo_search", {"query": "TARGET"})
                assert not search.is_error, search
                assert [row["path"] for row in search.structured_content["matches"]] == [
                    "decoy.py", "target.py",
                ]
                ambiguous = await client.call_tool("combo_context", {"name": "target"})
                assert ambiguous.structured_content["status"] == "ambiguous"
                context = await client.call_tool(
                    "combo_context", {"name": "target", "path": "target.py", "line": 1, "depth": 1},
                )
                assert not context.is_error, context
                assert [edge["caller"]["name"] for edge in context.structured_content["callers"]] == [
                    "middle",
                ]
                content = await client.call_tool("combo_search", {"query": "unique marker", "content": True})
                assert not content.is_error, content
                assert [row["path"] for row in content.structured_content["matches"]] == ["target.py"]
                complexity = await client.call_tool("combo_review", {"mode": "complexity", "limit": 1})
                assert not complexity.is_error, complexity
                assert complexity.structured_content["matches"][0]["path"] == "target.py"
                assert complexity.structured_content["matches"][0]["complexity"] == 2
                unused = await client.call_tool("combo_review", {"mode": "unused"})
                assert not unused.is_error, unused
                assert {row["name"] for row in unused.structured_content["matches"]} == {"entry", "decoy"}
                graph_results = []
                for name, arguments, _ in graph_operations:
                    response = await client.call_tool(name, arguments)
                    assert not response.is_error, response
                    graph_results.append(response.structured_content)
                return (
                    result.structured_content, search.structured_content,
                    context.structured_content, graph_results,
                )

    actual, search, context, graph_results = asyncio.run(asyncio.wait_for(exercise(), timeout=180))
    code, expected = invoke(repo, "impact", "--depth", "2")
    assert code == 0, expected
    assert actual == expected
    assert invoke(repo, "search", "TARGET") == (0, search)
    assert invoke(repo, "context", "target", "--path", "target.py", "--line", "1",
                  "--depth", "1") == (0, context)
    for (_, _, arguments), expected in zip(graph_operations, graph_results, strict=True):
        assert invoke(repo, *arguments) == (0, expected)


def test_watch_resync_and_failed_refresh(repo, monkeypatch):
    python_fixture(repo)
    service = ImpactService(repo)
    assert service.status()["status"] == "unavailable"
    watch = service.watch(interval=0.1)
    try:
        original = next(watch)
        assert original["status"] == "current"
        assert invoke(repo, "status") == (0, original)
        other = ImpactService(repo).watch(interval=0.1)
        with pytest.raises(ImpactError, match="already running"):
            next(other)
        code, refused = invoke(repo, "refresh", "--scope", "staged")
        assert code == 1
        assert "already running" in refused["error"]
        assert service.status() == original

        replacement = repo / "replacement.tmp"
        replacement.write_bytes(b"def target():\n    return 2\n")
        replacement.replace(repo / "target.py")
        (repo / "decoy.py").rename(repo / "moved.py")
        (repo / "entry.py").unlink()
        assert service.status()["status"] == "stale"

        def fail(*args):
            raise ImpactError("fixture grammar unavailable")

        with monkeypatch.context() as context:
            context.setattr(service, "_build", fail)
            failed = next(watch)
            assert failed["status"] == "stale"
            assert failed["generation"] == original["generation"]
            assert failed["refresh_error"] == "fixture grammar unavailable"
        recovered = next(watch)
        assert recovered["status"] == "current"
        assert recovered["generation"] != original["generation"]
        clean = ImpactService(repo, repo.parent / "clean-state")
        clean.refresh()
        actual = service.impact()
        expected = clean.impact()
        assert actual.pop("generation") != expected.pop("generation")
        assert actual == expected
    finally:
        watch.close()
    with closing(ImpactService(repo).watch(interval=0.1)) as restarted:
        assert next(restarted) == recovered


def test_snapshot_roundtrip_checks_contents_and_preserves_published_graph(repo):
    python_fixture(repo)
    write(repo, "target.py", "def target():\n    return 4\n")
    service = ImpactService(repo)
    service.refresh()
    snapshot = repo.parent / "snapshot"
    code, result = invoke(repo, "snapshot-export", str(snapshot))
    assert code == 0, result
    restored = ImpactService(repo, repo.parent / "restored")
    receipt = restored.import_snapshot(snapshot)
    assert receipt["status"] == "current"
    actual = restored.impact()
    expected = service.impact()
    assert actual.pop("generation") != expected.pop("generation")
    assert actual == expected
    assert restored.imports("target")["matches"] == service.imports("target")["matches"]
    payload = snapshot / "after.cgc"
    with payload.open("ab") as handler:
        handler.write(b"altered")
    with pytest.raises(ImpactError, match="checksum mismatch"):
        restored.import_snapshot(snapshot)
    assert restored.status() == receipt
    write(repo, "target.py", "def target():\n    return 5\n")
    with pytest.raises(ImpactError, match="does not match"):
        restored.import_snapshot(snapshot)


def test_typescript_rename_preview_is_read_only_and_checks_bindings(repo):
    compiler = os.environ.get("COMBO_TYPESCRIPT_TEST_PACKAGE")
    if not compiler:
        pytest.skip("Set COMBO_TYPESCRIPT_TEST_PACKAGE to the TypeScript 5.9.3 package path.")
    write(repo, "entry.ts", """export function target(x: string): string;
export function target(x: number): number;
export function target(x: string | number) { return x; }
export const usage = target(1);
""")
    write(repo, "alias.ts", 'import {target as alias} from "./entry";\nexport const a = alias(1);\n')
    write(repo, "direct.ts", 'import {target} from "./entry";\nexport const usage = target(1);\n')
    write(repo, "namespace.ts", 'import * as api from "./entry";\nexport const b = api.target(2);\n')
    write(repo, "decoy.ts", "const target = () => 2;\nexport const other = target();\n")
    commit(repo)
    service = ImpactService(repo)
    generation = service.refresh()["generation"]
    args = ("rename-preview", "entry.ts", "1", "17", "replacement", "--typescript", compiler)
    code, preview = invoke(repo, *args)
    assert code == 0, preview
    assert preview["generation"] == generation
    assert preview["coordinates"] == "utf-16"
    assert {(edit["path"], edit["line"]) for edit in preview["edits"]} == {
        ("entry.ts", 1), ("entry.ts", 2), ("entry.ts", 3), ("entry.ts", 4),
        ("alias.ts", 1), ("direct.ts", 1), ("direct.ts", 2), ("namespace.ts", 2),
    }
    assert len(preview["edits"]) == 8
    assert all(edit["original"] == "target" and edit["replacement"] == "replacement"
               and len(edit["source_hash"]) == 64 for edit in preview["edits"])
    assert git(repo, "status", "--porcelain") == ""

    collision = (*args[:4], "usage", *args[5:])
    assert invoke(repo, *collision)[0] == 1
    write(repo, "namespace.ts", 'import * as api from "./entry";\nexport const b = api["tar" + "get"];\n')
    code, stale = invoke(repo, *args)
    assert code == 1 and "stale" in stale["error"]
    service.refresh()
    code, uncertain = invoke(repo, *args)
    assert code == 1 and "TypeScript diagnostic 7053" in uncertain["error"]


def test_explicit_trace_is_bounded_and_excludes_namesake(repo):
    python_fixture(repo)
    service = ImpactService(repo)
    service.refresh()
    result = service.trace("entry")
    assert result["status"] == "current"
    assert [(edge["depth"], edge["caller"]["path"], edge["callee"]["path"], edge["call_line"])
            for edge in result["steps"]] == [
        (1, "entry.py", "middle.py", 4), (2, "middle.py", "target.py", 4),
    ]
    assert all(len(edge["callee"]["source_sha256"]) == 64 for edge in result["steps"])
    assert service.trace("target")["status"] == "ambiguous"
    capped = service.trace("entry", limit=1)
    assert capped["status"] == "partial"
    assert capped["truncated"]
    assert len(capped["steps"]) == 1


def test_process_search_ranks_callers_and_expands_evidence(repo):
    python_fixture(repo)
    service = ImpactService(repo)
    service.refresh()
    for query, expected in (("target", "middle.py"), ("middle", "entry.py")):
        lexical = service.search(query, limit=1)
        ranked = service.process_search(query, limit=1)
        assert lexical["matches"][0]["path"] != expected
        hit, = ranked["matches"]
        assert hit["entry"]["path"] == expected
        assert hit["edge"]["callee"] == hit["match"]
        expanded = service.trace(**hit["expand"])
        assert expanded["steps"][0]["caller"] == hit["entry"]
        assert expanded["steps"][0]["callee"] == hit["match"]
    service.refresh()
    with pytest.raises(ImpactError, match="older generation"):
        service.trace(**hit["expand"])


def test_index_reports_unresolved_import_call(repo):
    write(repo, "missing_dependency.py", "def other():\n    pass\n")
    write(repo, "entry.py", "from missing_dependency import unavailable\n\ndef run():\n    return unavailable()\n")
    commit(repo)
    receipt = ImpactService(repo).refresh()
    coverage = receipt["coverage"]["after"]
    assert coverage["parser"] == {"engine": "tree-sitter", "extensions": [".js", ".py", ".ts"]}
    assert coverage["unresolved_calls"] >= 1
    assert any(row["path"] == "entry.py" and row["line"] == 4
               and "unavailable" in row["name"] for row in coverage["unresolved_examples"])


def test_high_fanout_keeps_distinct_callers_and_reports_limit(repo):
    count = 275
    write(repo, "target.py", "def target():\n    return 1\n")
    for i in range(count):
        write(repo, f"caller_{i:03}.py",
              f"from target import target\n\ndef caller_{i:03}():\n    return target()\n")
    commit(repo)
    write(repo, "target.py", "def target():\n    return 2\n")
    service = ImpactService(repo)
    refresh = service.refresh()
    for side in ("before", "after"):
        assert refresh["coverage"][side]["indexed_files"] == count + 1
    context = service.context("target", depth=1, path="target.py")
    assert context["status"] == "current"
    assert len(context["callers"]) == count
    assert {edge["caller"]["name"] for edge in context["callers"]} == {
        f"caller_{i:03}" for i in range(count)
    }
    result = service.impact(depth=1)
    assert result["status"] == "partial"
    assert result["truncated"] is True
    assert [len(finding["callers"]) for finding in result["findings"]] == [275, 225]
    assert result == service.impact(depth=1)
    search = service.search("caller_", limit=10)
    assert search["truncated"] is True
    assert len(search["matches"]) == 10


def _grammar_cache():
    import os
    import tempfile

    return Path(os.environ.get("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR",
                               Path(tempfile.gettempdir()) / "combo-impact-test-grammars"))


@pytest.fixture(autouse=True)
def share_test_grammar_cache(monkeypatch):
    monkeypatch.setenv("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", str(_grammar_cache()))


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (b"a\nx\nb\n", b"a\ny\nb\n", {"before": [[2, 2]], "after": [[2, 2]]}),
        (b"a\nb\n", b"a\nx\nb\n", {"before": [], "after": [[2, 2]]}),
        (b"a\nx\nb\n", b"a\nb\n", {"before": [[2, 2]], "after": []}),
        (b"a\r\n", b"a\n", {"before": [], "after": []}),
        (b"", b"x\n", {"before": [], "after": [[1, 1]]}),
    ],
)
def test_line_ranges(before, after, expected):
    assert _ranges(before, after) == expected
