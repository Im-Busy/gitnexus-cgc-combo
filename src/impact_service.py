"""Publish and query isolated CGC generations for Git change analysis."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from difflib import SequenceMatcher
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4
from zipfile import BadZipFile

from filelock import FileLock, Timeout

from . import cgc_adapter
from .git_snapshot import ImpactError, Snapshot, comparison, language, repository, safe_path
from .git_snapshot import LANGUAGES


DEFAULT_DEPTH = 3
MAX_DEPTH = 8
MAX_CHANGES = 250
MAX_SYMBOLS = 250
MAX_EDGES = 500
MAX_SEARCH_RESULTS = 100
STATE_VERSION = 1
GENERATION = re.compile(r"[0-9a-f]{32}")


def _identity(before: Snapshot, after: Snapshot, changes: list[dict]) -> str:
    payload = json.dumps([before.identity(), after.identity(), changes], sort_keys=True)
    return sha256(payload.encode("ascii")).hexdigest()


def _limits(depth: int) -> None:
    if type(depth) is not int or not 1 <= depth <= MAX_DEPTH:
        raise ImpactError(f"Depth must be an integer from 1 to {MAX_DEPTH}.")


def _ranges(left: bytes, right: bytes) -> dict[str, list[list[int]]]:
    before, after = (source.replace(b"\r\n", b"\n").splitlines() for source in (left, right))
    if not left:
        before = []
    if not right:
        after = []
    prefix = 0
    common = min(len(before), len(after))
    while prefix < common and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while suffix < common - prefix and before[-suffix - 1] == after[-suffix - 1]:
        suffix += 1
    old_middle = before[prefix:len(before) - suffix]
    new_middle = after[prefix:len(after) - suffix]
    if len(old_middle) * len(new_middle) > 2_000_000:
        raise ImpactError("Changed region exceeds the line comparison budget.")
    result: dict[str, list[list[int]]] = {"before": [], "after": []}
    lines = SequenceMatcher(None, old_middle, new_middle, autojunk=False)
    for tag, a, b, c, d in lines.get_opcodes():
        if tag != "equal":
            if a < b:
                result["before"].append([prefix + a + 1, prefix + b])
            if c < d:
                result["after"].append([prefix + c + 1, prefix + d])
    return result


def _anchor(node: dict, root: Path, inventory: dict[str, str]) -> dict:
    path = Path(node["path"]).relative_to(root).as_posix()
    owner = node["owner"]
    return {
        "path": path,
        "name": node["name"],
        "qualified_name": f"{owner}.{node['name']}" if isinstance(owner, str) and owner else node["name"],
        "kind": "module" if node["synthetic"] else "function",
        "start_line": node["start_line"],
        "end_line": node["end_line"],
        "occurrence": node["occurrence"] or 0,
        "source_sha256": inventory[path],
    }


def _node_key(node: dict) -> tuple:
    return node["path"], node["name"], node["start_line"], node["occurrence"] or 0


def _has_coverage_gaps(coverage: dict) -> bool:
    return any(coverage[key] for key in ("missing_files", "parse_failures", "excluded_sources"))


def _result_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_SEARCH_RESULTS:
        raise ImpactError(f"Limit must be an integer from 1 to {MAX_SEARCH_RESULTS}.")


def _bundle_digest(path: Path) -> str:
    with path.open("rb") as stream:
        if path.stat().st_size > cgc_adapter.MAX_BUNDLE_BYTES:
            raise ImpactError("Snapshot bundle exceeds the size limit.")
        digest = sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        return digest.hexdigest()


def _upstream(session, seed: dict, root: Path, inventory: dict[str, str],
              depth: int, budget: int) -> tuple[list[dict], bool]:
    queue = deque([(seed, 1)])
    seen = {_node_key(seed)}
    edges = []
    while queue:
        target, level = queue.popleft()
        rows, cut = cgc_adapter.callers(session, target, root.as_posix() + "/", budget - len(edges))
        for caller in rows:
            edges.append({
                "depth": level,
                "caller": _anchor(caller, root, inventory),
                "callee": _anchor(target, root, inventory),
                "call_line": caller["call_line"],
                "resolution": {
                    "CALLS": "resolved", "HEURISTIC_CALLS": "inferred",
                    "IMPORT_BINDING": "import_binding",
                }[caller["relation"]],
                "resolution_tier": caller["resolution_tier"],
                "confidence": caller["confidence"],
            })
            key = _node_key(caller)
            if level < depth and key not in seen:
                seen.add(key)
                queue.append((caller, level + 1))
        if cut:
            return edges, True
    return edges, False


class ImpactService:
    def __init__(self, repo_path: str | Path, state_dir: str | Path | None = None):
        self.repo = repository(Path(repo_path))
        if state_dir is None:
            from .git_snapshot import git

            git_dir = Path(os.fsdecode(git(self.repo, "rev-parse", "--absolute-git-dir").rstrip(b"\r\n")))
            state_dir = git_dir / "combo-impact"
        self.state_dir = Path(state_dir).resolve()
        self.pointer = self.state_dir / "current.json"
        self.lock = FileLock(str(self.state_dir / "operation.lock"), timeout=2)

    def _read(self) -> dict:
        try:
            state = json.loads(self.pointer.read_text(encoding="utf-8"))
            if (state["version"] != STATE_VERSION or state["repository"] != str(self.repo)
                    or not GENERATION.fullmatch(state["generation"])):
                raise ValueError("state belongs to a different repository or format")
        except FileNotFoundError as exc:
            raise ImpactError("No generation is available. Run combo-impact refresh.") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise ImpactError(f"Invalid index state: {exc}") from exc
        return state

    def _build(self, db: Path, roots: list[Path], profile: Path) -> list[dict]:
        # CGC must not load user settings or opt into external indexers or embeddings.
        env = {key: os.environ[key] for key in (
            "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "LANG",
            "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        ) if key in os.environ}
        env.update({
            "HOME": str(profile),
            "USERPROFILE": str(profile),
            "APPDATA": str(profile),
            "LOCALAPPDATA": str(profile),
            "PYTHONUTF8": "1",
            "SCIP_INDEXER": "false",
            "ENABLE_VECTOR_RESOLVE": "false",
            "TREE_SITTER_LANGUAGE_PACK_CACHE_DIR": os.environ.get(
                "TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", str(self.state_dir / "grammars")),
        })
        result = subprocess.run(
            [sys.executable, "-I", "-m", "src.cgc_adapter", str(db), *map(str, roots)],
            cwd=profile, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=600,
        )
        if result.returncode:
            raise ImpactError(f"CGC indexing failed: {result.stderr.strip()[-2000:]}")
        try:
            return json.loads(result.stdout.splitlines()[-1])
        except (IndexError, ValueError) as exc:
            raise ImpactError("CGC did not return a valid index summary.") from exc

    def refresh(self, scope: str = "all", base: str | None = None) -> dict:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self._writer_lease():
            return self._refresh_locked(scope, base)

    @contextmanager
    def _writer_lease(self):
        lease = FileLock(str(self.state_dir / "watch.lock"), timeout=0)
        try:
            with lease:
                yield
        except Timeout as exc:
            raise ImpactError("A watcher or writer is already running for this repository state.") from exc

    def _refresh_locked(self, scope: str, base: str | None) -> dict:
        try:
            with self.lock:
                return self._refresh(scope, base)
        except Timeout as exc:
            raise ImpactError("The index is busy. Retry after the current operation finishes.") from exc

    def status(self, scope: str = "all", base: str | None = None) -> dict:
        """Describe the last published generation and its freshness."""
        report = {"repository": str(self.repo), "scope": scope, "base": base}
        if not self.pointer.exists():
            return {**report, "status": "unavailable", "generation": None}
        state = self._read()
        report.update(
            generation=state["generation"], indexed_at=state["indexed_at"],
            coverage=state["coverage"],
        )
        if state["scope"] != scope or state["base"] != base:
            return {**report, "status": "stale"}
        if not (self.state_dir / state["generation"]).is_dir():
            if any(summary["indexed_files"] for summary in state["coverage"].values()):
                return {**report, "status": "unavailable"}
        if state["fingerprint"] != _identity(*comparison(self.repo, scope, base)):
            return {**report, "status": "stale"}
        gaps = any(_has_coverage_gaps(summary) for summary in state["coverage"].values())
        return {**report, "status": "partial" if gaps else "current"}

    def watch(self, scope: str = "all", base: str | None = None, *, interval: float = 2):
        """Poll Git snapshots under one watcher lease and emit generation changes."""
        if not 0.1 <= interval <= 300:
            raise ImpactError("Polling interval must be between 0.1 and 300 seconds.")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lease = FileLock(str(self.state_dir / "watch.lock"), timeout=0)
        last_report = None
        try:
            with lease:
                while True:
                    report = self.status(scope, base)
                    if report["status"] in ("stale", "unavailable"):
                        try:
                            self._refresh_locked(scope, base)
                        except (ImpactError, OSError, subprocess.TimeoutExpired) as exc:
                            report["refresh_error"] = str(exc)
                        else:
                            report = self.status(scope, base)
                    if report != last_report:
                        last_report = report
                        yield report
                    sleep(interval)
        except Timeout as exc:
            raise ImpactError("A watcher is already running for this repository state.") from exc

    def _refresh(self, scope: str, base: str | None) -> dict:
        before, after, changes = comparison(self.repo, scope, base)
        previous = self._read()["generation"] if self.pointer.exists() else None
        generation = uuid4().hex
        db = self.state_dir / generation
        published = False
        try:
            with TemporaryDirectory(prefix="combo-impact-") as directory:
                scratch = Path(directory).resolve()
                profile = scratch / "profile"
                profile.mkdir()
                roots = [scratch / "before", scratch / "after"]
                for root, snapshot in zip(roots, (before, after)):
                    root.mkdir()
                    for path, source in snapshot.files.items():
                        target = safe_path(root, path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with target.open("xb") as handle:
                            handle.write(source.content)
                summaries = self._build(db, roots, profile)
                for snapshot, summary in zip((before, after), summaries, strict=True):
                    summary["excluded_sources"] = dict(sorted(snapshot.excluded.items()))
                    summary["parser"] = {"engine": "tree-sitter", "extensions": sorted(LANGUAGES)}
                fingerprint = _identity(before, after, changes)
                if fingerprint != _identity(*comparison(self.repo, scope, base)):
                    raise ImpactError("Repository changed during refresh. Run refresh again.")
                state = {
                    "version": STATE_VERSION, "repository": str(self.repo), "generation": generation,
                    "scope": scope, "base": base, "fingerprint": fingerprint,
                    "indexed_at": datetime.now(timezone.utc).isoformat(),
                    "roots": dict(zip(("before", "after"), map(str, roots))),
                    "coverage": dict(zip(("before", "after"), summaries)),
                }
            self._publish(state)
            published = True
        finally:
            if not published:
                self._discard(db)
        if previous:
            self._discard(self.state_dir / previous)
        return {key: state[key] for key in
                ("repository", "generation", "scope", "base", "indexed_at", "coverage")}

    def _publish(self, state: dict) -> None:
        temporary = self.state_dir / f"{state['generation']}.json"
        try:
            temporary.write_text(json.dumps(state), encoding="utf-8")
            temporary.replace(self.pointer)
        finally:
            temporary.unlink(missing_ok=True)

    def export_snapshot(self, destination: Path, scope: str = "all", base: str | None = None) -> dict:
        """Export the current graph and comparison receipt to a new directory."""
        destination = destination.absolute()
        if destination.exists():
            raise ImpactError("Choose a new directory for the snapshot export.")
        with self._current(scope, base) as (state, _, _, _):
            with TemporaryDirectory(prefix=".combo-export-", dir=destination.parent) as directory:
                stage = Path(directory) / "snapshot"
                stage.mkdir()
                digests = {}
                for side, root in state["roots"].items():
                    if state["coverage"][side]["indexed_files"]:
                        target = stage / f"{side}.cgc"
                        cgc_adapter.export_snapshot(self.state_dir / state["generation"], Path(root), target)
                        digests[side] = _bundle_digest(target)
                receipt = {key: state[key] for key in (
                    "scope", "base", "fingerprint", "indexed_at", "coverage",
                )}
                receipt.update(version=STATE_VERSION, cgc="0.6.15", bundles=digests)
                (stage / "manifest.json").write_text(json.dumps(receipt), encoding="utf-8")
                stage.rename(destination)
        return {"status": "exported", "generation": state["generation"], "path": str(destination)}

    def import_snapshot(self, source: Path, scope: str = "all", base: str | None = None) -> dict:
        """Restore a verified local export for the current Git comparison."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            with self._writer_lease(), self.lock:
                return self._import_snapshot(source, scope, base)
        except Timeout as exc:
            raise ImpactError("The index is busy. Retry after the current operation finishes.") from exc
        except (BadZipFile, KeyError, TypeError, ValueError) as exc:
            raise ImpactError(f"Invalid snapshot bundle: {exc}") from exc

    def _import_snapshot(self, source: Path, scope: str, base: str | None) -> dict:
        with (source / "manifest.json").open(encoding="utf-8") as manifest:
            receipt = json.loads(manifest.read(1024 * 1024))
        if receipt["version"] != STATE_VERSION or receipt["cgc"] != "0.6.15":
            raise ImpactError("Snapshot version is incompatible with the installed indexer.")
        before, after, changes = comparison(self.repo, scope, base)
        fingerprint = _identity(before, after, changes)
        if (receipt["scope"], receipt["base"], receipt["fingerprint"]) != (scope, base, fingerprint):
            raise ImpactError("Snapshot does not match the current Git comparison.")
        coverage = receipt["coverage"]
        inventory = {"before": before, "after": after}
        if set(coverage) != set(inventory) or set(receipt["bundles"]) != {
            side for side, summary in coverage.items() if summary["indexed_files"]
        }:
            raise ImpactError("Snapshot coverage and bundle list disagree.")
        previous = self._read()["generation"] if self.pointer.exists() else None
        generation = uuid4().hex
        graph = self.state_dir / generation
        roots = {side: self.state_dir / "snapshots" / generation / side for side in inventory}
        published = False
        try:
            with TemporaryDirectory(prefix="combo-restore-") as directory:
                bundles = []
                for side, digest in receipt["bundles"].items():
                    original = source / f"{side}.cgc"
                    staged = Path(directory) / original.name
                    if original.stat().st_size > cgc_adapter.MAX_BUNDLE_BYTES:
                        raise ImpactError("Snapshot bundle exceeds the size limit.")
                    shutil.copyfile(original, staged)
                    if _bundle_digest(staged) != digest:
                        raise ImpactError(f"Snapshot checksum mismatch on {side}.")
                    bundles.append((staged, roots[side]))
                if bundles:
                    cgc_adapter.import_snapshots(graph, bundles)
            if fingerprint != _identity(*comparison(self.repo, scope, base)):
                raise ImpactError("Repository changed during snapshot import.")
            self._publish({
                "version": STATE_VERSION, "repository": str(self.repo), "generation": generation,
                "scope": scope, "base": base, "fingerprint": fingerprint,
                "indexed_at": receipt["indexed_at"], "coverage": coverage,
                "roots": {side: str(root) for side, root in roots.items()},
            })
            published = True
        finally:
            if not published:
                self._discard(graph)
        if previous:
            self._discard(self.state_dir / previous)
        return self.status(scope, base)

    def _discard(self, path: Path) -> None:
        if path.is_dir() and path.resolve().parent == self.state_dir and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)

    def impact(self, depth: int = DEFAULT_DEPTH, scope: str = "all", base: str | None = None) -> dict:
        _limits(depth)
        with self._current(scope, base) as (state, before, after, changes):
            return self._impact(state, before, after, changes, depth)

    @contextmanager
    def _current(self, scope: str, base: str | None):
        if not self.pointer.exists():
            raise ImpactError("No generation is available. Run combo-impact refresh.")
        try:
            with self.lock:
                state = self._read()
                before, after, changes = comparison(self.repo, scope, base)
                if (scope, base, _identity(before, after, changes)) != (
                    state["scope"], state["base"], state["fingerprint"],
                ):
                    raise ImpactError("The index is stale for this comparison. Run refresh with the same scope and base.")
                yield state, before, after, changes
                if state["fingerprint"] != _identity(*comparison(self.repo, scope, base)):
                    raise ImpactError("Repository changed during analysis. Run refresh again.")
        except Timeout as exc:
            raise ImpactError("The index is busy. Retry after the current operation finishes.") from exc

    @contextmanager
    def _graph(self, state: dict):
        graph = self.state_dir / state["generation"]
        if not graph.is_dir():
            raise ImpactError("The indexed graph is missing. Run combo-impact refresh.")
        try:
            manager = cgc_adapter.open_read(graph)
            try:
                with manager.get_read_driver(timeout_s=10, tool="combo-impact").session() as session:
                    yield session
            finally:
                manager.close_driver()
        except (ValueError, RuntimeError) as exc:
            raise ImpactError(f"Could not query the CGC generation: {exc}") from exc

    def rename_preview(self, path: str, line: int, column: int, name: str, compiler: Path) -> dict:
        """Preview TypeScript identifier edits against the current working snapshot."""
        from .git_snapshot import git

        if line < 1 or column < 1 or not name or len(name) > 128:
            raise ImpactError("Provide a positive line and column and a name of 1 to 128 characters.")
        if not compiler.is_absolute() or not (compiler / "lib" / "typescript.js").is_file():
            raise ImpactError("Provide the absolute path to the installed TypeScript 5.9.3 package.")
        with self._current("all", None) as (state, _, after, _):
            if path not in after.files or not path.endswith(".ts"):
                raise ImpactError("Choose an included TypeScript source path.")
            paths = git(self.repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
            for raw in paths.split(b"\0"):
                candidate = Path(os.fsdecode(raw))
                if (candidate.suffix in {".js", ".jsx", ".mjs", ".cjs", ".tsx", ".mts", ".cts"}
                        or (candidate.name.startswith("tsconfig") and candidate.suffix == ".json")):
                    raise ImpactError("Rename preview supports self-contained .ts projects without a tsconfig.")
            if any(path.endswith(".ts") for path in after.excluded):
                raise ImpactError("Rename preview requires complete TypeScript source coverage.")
            files = {key: source.content.decode("utf-8") for key, source in after.files.items()
                     if key.endswith(".ts")}
            if len(files) > 200 or sum(len(text) for text in files.values()) > 4_000_000:
                raise ImpactError("Rename preview exceeds the supported TypeScript source limits.")
            runner = Path(__file__).with_name("rename_preview.cjs")
            with TemporaryDirectory(prefix="combo-rename-") as workspace:
                env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
                result = subprocess.run(
                    ["node", str(runner)], cwd=workspace, env=env, capture_output=True, timeout=30,
                    input=json.dumps({"files": files, "path": path, "line": line, "column": column,
                                      "name": name, "compiler": str(compiler / "lib" / "typescript.js")}),
                    encoding="utf-8",
                )
            if result.returncode:
                error = next((line[7:] for line in result.stderr.splitlines() if line.startswith("Error: ")),
                             "TypeScript could not verify the preview.")
                raise ImpactError(error)
            edits = json.loads(result.stdout)
            for edit in edits:
                edit["source_hash"] = after.files[edit["path"]].digest
            return {
                "version": STATE_VERSION, "repository": str(self.repo), "generation": state["generation"],
                "compiler": "typescript@5.9.3", "status": "preview", "coordinates": "utf-16", "edits": edits,
            }

    def search(self, query: str, *, scope: str = "all", base: str | None = None,
               path: str | None = None, limit: int = 25, content: bool = False) -> dict:
        """Search function names or content in the indexed after snapshot."""
        if type(content) is not bool:
            raise ImpactError("Content must be a boolean.")
        return self._lookup(query, scope, base, path=path, limit=limit, content=content)

    def process_search(self, query: str, *, scope: str = "all", base: str | None = None,
                       limit: int = 10) -> dict:
        """Rank functions that lead to an indexed name or content match."""
        _result_limit(limit)
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            raise ImpactError("Provide a search query of 1 to 200 characters.")
        query = query.strip()
        with self._current(scope, base) as (state, _, after, _):
            root = Path(state["roots"]["after"])
            prefix = root.as_posix() + "/"
            inventory = {path: source.digest for path, source in after.files.items()}
            coverage = state["coverage"]["after"]
            candidates = {}
            truncated = False
            if inventory:
                with self._graph(state) as session:
                    seeds = {}
                    for content in (False, True):
                        rows = cgc_adapter.find_symbols(
                            session, prefix, query, exact=False, path=None, line=None,
                            limit=26, content=content,
                        )
                        truncated |= len(rows) > 25
                        for row in rows[:25]:
                            seeds.setdefault(_node_key(row), row)
                    budget = MAX_EDGES
                    for seed in seeds.values():
                        match = _anchor(seed, root, inventory)
                        candidates.setdefault(_node_key(seed), (0, match, match, None))
                        edges, cut = _upstream(session, seed, root, inventory, 1, budget)
                        budget -= len(edges)
                        truncated |= cut
                        for edge in edges:
                            caller = edge["caller"]
                            if caller["kind"] == "module":
                                continue
                            key = (prefix + caller["path"], caller["name"],
                                   caller["start_line"], caller["occurrence"])
                            score = 2 if caller["path"] != match["path"] else 1
                            if key not in candidates or score > candidates[key][0]:
                                candidates[key] = (score, caller, match, edge)
            ranked = sorted(candidates.values(), key=lambda row: (
                -row[0], row[1]["path"], row[1]["start_line"], row[1]["occurrence"],
            ))
            truncated |= len(ranked) > limit
            return {
                "version": STATE_VERSION, "generation": state["generation"],
                "repository": str(self.repo), "coverage": coverage, "truncated": truncated,
                "status": "partial" if truncated or _has_coverage_gaps(coverage) else "current",
                "matches": [
                    {"entry": entry, "match": match, "edge": edge, "score": score,
                     "expand": {"name": entry["name"], "path": entry["path"],
                                "line": entry["start_line"], "occurrence": entry["occurrence"],
                                "scope": scope, "generation": state["generation"],
                                **({"base": base} if base else {})}}
                    for score, entry, match, edge in ranked[:limit]
                ],
            }

    def context(self, name: str, *, scope: str = "all", base: str | None = None,
                path: str | None = None, line: int | None = None, depth: int = DEFAULT_DEPTH) -> dict:
        """List upstream callers for one exact function name and location."""
        _limits(depth)
        if line is not None and (type(line) is not int or line < 1 or path is None):
            raise ImpactError("A positive line number requires a repository-relative path.")
        return self._lookup(name, scope, base, path=path, line=line, depth=depth, limit=25)

    def _lookup(self, query: str, scope: str, base: str | None, *, path: str | None,
                limit: int, line: int | None = None, depth: int | None = None,
                content: bool = False) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            raise ImpactError("Provide a nonempty symbol name of at most 200 characters.")
        _result_limit(limit)
        if path is not None and (not isinstance(path, str) or not path):
            raise ImpactError("Provide a repository-relative path.")
        with self._current(scope, base) as (state, _, after, _):
            root = Path(state["roots"]["after"])
            full_path = safe_path(root, path).as_posix() if path is not None else None
            inventory = {name: source.digest for name, source in after.files.items()}
            report = {
                "version": STATE_VERSION, "generation": state["generation"], "side": "after",
                "repository": str(self.repo), "coverage": state["coverage"]["after"],
                "status": "current", "matches": [], "truncated": False,
            }
            if after.files:
                with self._graph(state) as session:
                    rows = cgc_adapter.find_symbols(
                        session, root.as_posix() + "/", query.strip(), exact=depth is not None,
                        path=full_path, line=line, limit=limit + 1, content=content,
                    )
                    report["matches"] = [_anchor(row, root, inventory) for row in rows[:limit]]
                    report["truncated"] = len(rows) > limit
                    if depth is not None and len(rows) == 1:
                        edges, cut = _upstream(session, rows[0], root, inventory, depth, MAX_EDGES)
                        report.update(callers=edges, depth=depth, truncated=cut)
                    elif depth is not None and len(rows) > 1:
                        report["status"] = "ambiguous"
            if report["status"] == "current" and (
                report["truncated"] or _has_coverage_gaps(report["coverage"])
            ):
                report["status"] = "partial"
            return report

    def review(self, mode: str, *, scope: str = "all", base: str | None = None,
               limit: int = 25) -> dict:
        """List complexity scores or static unused-function candidates."""
        if mode not in ("complexity", "unused"):
            raise ImpactError("Choose complexity or unused.")
        _result_limit(limit)
        with self._current(scope, base) as (state, _, after, _):
            coverage = state["coverage"]["after"]
            root = Path(state["roots"]["after"])
            inventory = {name: source.digest for name, source in after.files.items()}
            rows = []
            if inventory:
                with self._graph(state) as session:
                    rows = cgc_adapter.review_symbols(session, root.as_posix() + "/", mode, limit + 1)
            truncated = len(rows) > limit
            return {
                "version": STATE_VERSION, "generation": state["generation"], "side": "after",
                "repository": str(self.repo), "coverage": coverage, "mode": mode,
                "status": "partial" if truncated or _has_coverage_gaps(coverage) else "current",
                "matches": [
                    {**_anchor(row, root, inventory), "complexity": row["complexity"]}
                    for row in rows[:limit]
                ],
                "truncated": truncated,
            }

    def call_chain(self, start: str, end: str, *, scope: str = "all", base: str | None = None,
                   start_path: str | None = None, end_path: str | None = None,
                   depth: int = 5, limit: int = 10) -> dict:
        """Find bounded call chains between uniquely identified functions."""
        _limits(depth)
        _result_limit(limit)
        if not isinstance(start, str) or not start.strip() or not isinstance(end, str) or not end.strip():
            raise ImpactError("Start and end function names are required.")
        with self._current(scope, base) as (state, _, after, _):
            root = Path(state["roots"]["after"])
            inventory = {name: source.digest for name, source in after.files.items()}
            prefix = root.as_posix() + "/"
            first_path = (root / safe_path(root, start_path)).resolve().as_posix() if start_path else None
            last_path = (root / safe_path(root, end_path)).resolve().as_posix() if end_path else None
            raw = {
                "chains": [], "ambiguous_start": False, "ambiguous_end": False,
                "missing_start": True, "missing_end": True, "truncated": False,
            }
            if after.files:
                with self._graph(state) as session:
                    raw = cgc_adapter.call_chains(
                        session, prefix, start, end, depth=depth,
                        start_path=first_path, end_path=last_path, limit=limit,
                    )
            result = {
                **raw,
                "version": STATE_VERSION,
                "generation": state["generation"],
                "repository": str(self.repo),
                "depth": depth,
            }
            result["chains"] = [
                {
                    **chain,
                    "function_chain": [
                        _anchor(node, root, inventory) for node in chain["function_chain"]
                    ],
                }
                for chain in raw["chains"]
            ]
            coverage = state["coverage"]["after"]
            if result["truncated"] or _has_coverage_gaps(coverage):
                result["status"] = "partial"
            elif raw["ambiguous_start"] or raw["ambiguous_end"]:
                result["status"] = "ambiguous"
            elif raw["missing_start"] or raw["missing_end"]:
                result["status"] = "not_found"
            else:
                result["status"] = "current"
            result["coverage"] = coverage
            return result

    def imports(self, module: str, *, scope: str = "all", base: str | None = None,
                limit: int = 25) -> dict:
        """List indexed files that import a module or relative source path."""
        if not isinstance(module, str) or not module.strip() or len(module) > 200:
            raise ImpactError("Provide a module query of 1 to 200 characters.")
        _result_limit(limit)
        with self._current(scope, base) as (state, _, after, _):
            root = Path(state["roots"]["after"])
            rows = []
            if after.files:
                with self._graph(state) as session:
                    rows = cgc_adapter.imports(session, root.as_posix() + "/", module, limit + 1)
            matches = [
                {**row, "path": Path(row["path"]).relative_to(root).as_posix()}
                for row in rows[:limit]
            ]
            coverage = state["coverage"]["after"]
            truncated = len(rows) > limit
            return {
                "version": STATE_VERSION, "generation": state["generation"],
                "repository": str(self.repo), "status": "partial" if truncated or _has_coverage_gaps(coverage) else "current",
                "coverage": coverage, "matches": matches, "truncated": truncated,
            }

    def trace(self, name: str, *, scope: str = "all", base: str | None = None,
              path: str | None = None, depth: int = 3, limit: int = 25,
              line: int | None = None, occurrence: int | None = None,
              generation: str | None = None) -> dict:
        """Expand indexed calls forward from one qualified entry function."""
        _limits(depth)
        _result_limit(limit)
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ImpactError("Provide an entry function name of 1 to 200 characters.")
        if line is not None and (type(line) is not int or line < 1 or not path):
            raise ImpactError("A positive line number requires a repository-relative path.")
        if occurrence is not None and (type(occurrence) is not int or occurrence < 0 or line is None):
            raise ImpactError("A nonnegative occurrence requires a source line.")
        with self._current(scope, base) as (state, _, after, _):
            if generation is not None and generation != state["generation"]:
                raise ImpactError("The expansion belongs to an older generation. Run search again.")
            root = Path(state["roots"]["after"])
            prefix = root.as_posix() + "/"
            full_path = (root / safe_path(root, path)).resolve().as_posix() if path else None
            inventory = {name: source.digest for name, source in after.files.items()}
            coverage = state["coverage"]["after"]
            result = {
                "version": STATE_VERSION, "repository": str(self.repo), "generation": state["generation"],
                "coverage": coverage, "status": "not_found", "matches": [], "steps": [],
                "truncated": False, "view": "static_call_trace",
            }
            if not after.files:
                if _has_coverage_gaps(coverage):
                    result["status"] = "partial"
                return result
            with self._graph(state) as session:
                entries = cgc_adapter.find_symbols(
                    session, prefix, name, exact=True, path=full_path, line=line,
                    limit=limit + 1, occurrence=occurrence,
                )
                result["matches"] = [_anchor(node, root, inventory) for node in entries[:limit]]
                result["truncated"] = len(entries) > limit
                if len(entries) > 1:
                    result["status"] = "ambiguous"
                if len(entries) == 1:
                    entry = entries[0]
                    queue = deque([(entry, 1)])
                    seen = {_node_key(entry)}
                    result["status"] = "current"
                    while queue:
                        source, level = queue.popleft()
                        edges, cut = cgc_adapter.callees(session, source, prefix, limit - len(result["steps"]))
                        for target in edges:
                            result["steps"].append({
                                "depth": level, "caller": _anchor(source, root, inventory),
                                "callee": _anchor(target, root, inventory),
                                "call_line": target["call_line"],
                                "resolution": {"CALLS": "indexed", "HEURISTIC_CALLS": "inferred",
                                               "IMPORT_BINDING": "import_binding"}[target["relation"]],
                                "resolution_tier": target["resolution_tier"],
                                "confidence": target["confidence"],
                            })
                            key = _node_key(target)
                            if level < depth and key not in seen:
                                queue.append((target, level + 1))
                                seen.add(key)
                        if cut:
                            result["truncated"] = True
                            break
                if result["truncated"] or _has_coverage_gaps(coverage):
                    result["status"] = "partial"
            return result

    def hierarchy(self, name: str, *, scope: str = "all", base: str | None = None,
                  path: str | None = None, limit: int = 25) -> dict:
        """Return indexed parent and child classes for a class name."""
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ImpactError("Provide a class name of 1 to 200 characters.")
        _result_limit(limit)
        with self._current(scope, base) as (state, _, after, _):
            root = Path(state["roots"]["after"])
            full_path = (root / safe_path(root, path)).resolve().as_posix() if path else None
            rows, truncated = [], False
            if after.files:
                with self._graph(state) as session:
                    rows, truncated = cgc_adapter.hierarchy(
                        session, root.as_posix() + "/", name, full_path, limit,
                    )
            matches = [
                {
                    "name": row["name"],
                    "path": Path(row["path"]).relative_to(root).as_posix(),
                    "line": row["line"],
                    "parents": [
                        {**parent, "path": Path(parent["path"]).relative_to(root).as_posix()}
                        for parent in row["parents"]
                    ],
                    "children": [
                        {**child, "path": Path(child["path"]).relative_to(root).as_posix()}
                        for child in row["children"]
                    ],
                }
                for row in rows
            ]
            coverage = state["coverage"]["after"]
            return {
                "version": STATE_VERSION, "generation": state["generation"],
                "repository": str(self.repo), "status": "partial" if truncated or _has_coverage_gaps(coverage) else "current",
                "coverage": coverage, "matches": matches, "truncated": truncated,
            }

    def query(self, statement: str, *, scope: str = "all", base: str | None = None) -> dict:
        """Run read-only Cypher against both snapshots in the current generation."""
        statement = cgc_adapter.validate_query(statement)
        with self._current(scope, base) as (state, before, after, _):
            result = {"rows": [], "returned": 0, "truncated": False, "result_bytes": 0}
            if before.files or after.files:
                params = {
                    f"{side}_prefix": Path(path).as_posix() + "/"
                    for side, path in state["roots"].items()
                }
                with self._graph(state) as session:
                    result = cgc_adapter.read_query(session, statement, params)
            return {
                **result, "version": STATE_VERSION, "generation": state["generation"],
                "repository": str(self.repo), "snapshot_roots": state["roots"],
                "coverage": state["coverage"],
                "status": "partial" if result["truncated"] or any(
                    _has_coverage_gaps(coverage) for coverage in state["coverage"].values()
                ) else "current",
            }

    def _impact(self, state: dict, before: Snapshot, after: Snapshot,
                changes: list[dict], depth: int) -> dict:
        sides = {"before": before, "after": after}
        roots = {side: Path(path) for side, path in state["roots"].items()}
        inventories = {side: {path: source.digest for path, source in snap.files.items()}
                       for side, snap in sides.items()}
        diagnostics = []
        findings = []
        used_edges = 0
        truncated = len(changes) > MAX_CHANGES
        graph = self.state_dir / state["generation"]
        if changes and any(s.files for s in sides.values()) and not graph.is_dir():
            raise ImpactError("The indexed graph is missing. Run combo-impact refresh.")

        def collect(session):
            nonlocal used_edges, truncated
            for change in changes[:MAX_CHANGES]:
                old, new = change["old_path"], change["new_path"]
                if not any(path and language(path) for path in (old, new)):
                    diagnostics.append({"path": new or old, "reason": "unsupported_language"})
                    continue
                old_source = before.files.get(old)
                new_source = after.files.get(new)
                try:
                    ranges = _ranges(old_source.content if old_source else b"",
                                     new_source.content if new_source else b"")
                except ImpactError as exc:
                    diagnostics.append({"path": new or old, "reason": str(exc)})
                    continue
                mapped = False
                for side, path in (("before", old), ("after", new)):
                    if path in sides[side].excluded:
                        diagnostics.append({"path": path, "side": side,
                                            "reason": sides[side].excluded[path]})
                    if session is None or path not in inventories[side]:
                        continue
                    root = roots[side]
                    candidates = cgc_adapter.symbols(session, (root / path).as_posix(), MAX_SYMBOLS + 1)
                    truncated |= len(candidates) > MAX_SYMBOLS
                    spans = ranges[side]
                    for symbol in candidates[:MAX_SYMBOLS]:
                        if not change["status"].startswith("R") and not any(
                            symbol["start_line"] <= end and (symbol["end_line"] or symbol["start_line"]) >= start
                            for start, end in spans
                        ):
                            continue
                        if len(findings) == MAX_SYMBOLS:
                            truncated = True
                            return
                        edges, cut = _upstream(session, symbol, root, inventories[side], depth,
                                               MAX_EDGES - used_edges)
                        used_edges += len(edges)
                        findings.append({"side": side, "symbol": _anchor(symbol, root, inventories[side]),
                                         "callers": edges, "truncated": cut})
                        truncated |= cut
                        mapped = True
                if not mapped:
                    diagnostics.append({"path": new or old, "reason": "no_function_anchor"})

        if changes and graph.is_dir():
            with self._graph(state) as session:
                collect(session)
        elif changes:
            collect(None)
        coverage = state["coverage"]
        partial = truncated or diagnostics or any(_has_coverage_gaps(row) for row in coverage.values())
        return {
            "version": STATE_VERSION, "status": "partial" if partial else "current",
            "repository": str(self.repo), "scope": state["scope"], "base": state["base"],
            "generation": state["generation"], "depth": depth,
            "coverage": coverage, "truncated": truncated,
            "changes": changes[:MAX_CHANGES], "findings": findings, "diagnostics": diagnostics,
            "summary": {"changed_files": len(changes), "symbol_anchors": len(findings),
                        "caller_edges": used_edges},
        }
