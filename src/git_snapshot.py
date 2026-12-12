"""Read Git comparison inputs without updating the index or working tree."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import os
import stat
import subprocess


SCOPES = ("unstaged", "staged", "all", "compare")
LANGUAGES = {".py": "python", ".ts": "typescript", ".js": "javascript"}
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SOURCE_FILES = 5_000
REGULAR_MODES = {b"100644", b"100755"}


class ImpactError(RuntimeError):
    """A comparison or index could not be prepared."""


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    result = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(root), *args],
        input=data, capture_output=True, env=env, timeout=60,
    )
    if result.returncode:
        raise ImpactError(result.stderr.decode("utf-8", "replace").strip() or "Git failed.")
    return result.stdout


def repository(path: Path) -> Path:
    return Path(os.fsdecode(git(path.resolve(), "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve()


def path_string(raw: bytes) -> str:
    return os.fsdecode(raw)


def language(path: str) -> str | None:
    return LANGUAGES.get(Path(path).suffix)


@dataclass(frozen=True)
class Source:
    digest: str
    content: bytes


@dataclass
class Snapshot:
    ref: str
    files: dict[str, Source]
    excluded: dict[str, str]

    def identity(self) -> dict:
        return {
            "ref": self.ref,
            "files": {path: source.digest for path, source in self.files.items()},
            "excluded": self.excluded,
        }


def safe_path(root: Path, name: str) -> Path:
    relative = Path(name)
    windows_unsafe = False
    if os.name == "nt":
        import ntpath

        is_reserved = getattr(ntpath, "isreserved", None)
        windows_unsafe = "\\" in name or any(
            is_reserved(part) if is_reserved else
            (part.rstrip(" .") != part or ":" in part or Path(part).is_reserved())
            for part in relative.parts
        )
    if relative.anchor or ".." in relative.parts or windows_unsafe:
        raise ImpactError(f"File path cannot be represented safely: {name!r}")
    return root / relative


def source_bytes(content: bytes) -> Source:
    return Source(sha256(content).hexdigest(), content)


def blob_snapshot(root: Path, ref: str, entries: dict[str, tuple[bytes, bytes]]) -> Snapshot:
    excluded = {p: "non_regular_file" for p, (mode, _) in entries.items()
                if mode not in REGULAR_MODES and language(p)}
    candidates = {p: oid for p, (mode, oid) in entries.items()
                  if mode in REGULAR_MODES and language(p)}
    if len(candidates) > MAX_SOURCE_FILES:
        raise ImpactError(f"Comparison exceeds {MAX_SOURCE_FILES} source files.")
    if not candidates:
        return Snapshot(ref, {}, excluded)
    oids = sorted(set(candidates.values()))
    lookup = b"\n".join(oids) + b"\n"
    stats = {}
    for oid, row in zip(oids, git(root, "cat-file", "--batch-check", data=lookup).splitlines()):
        fields = row.split()
        if len(fields) != 3 or fields[:2] != [oid, b"blob"]:
            raise ImpactError("Git returned an unavailable source blob.")
        stats[oid] = int(fields[2])
    if len(stats) != len(oids):
        raise ImpactError("Git returned an incomplete blob inventory.")
    if sum(stats[oid] for oid in candidates.values() if stats[oid] <= MAX_FILE_BYTES) > MAX_SOURCE_BYTES:
        raise ImpactError("Comparison exceeds the source size limit.")
    selected = [oid for oid in oids if stats[oid] <= MAX_FILE_BYTES]
    payload = git(root, "cat-file", "--batch", data=b"\n".join(selected) + b"\n") if selected else b""
    offset = 0
    sources = {}
    for oid in selected:
        count = stats[oid]
        header = b"%s blob %d\n" % (oid, count)
        if not payload.startswith(header, offset):
            raise ImpactError("Git returned an inconsistent source blob.")
        offset += len(header)
        content = payload[offset:offset + count]
        if len(content) != count or payload[offset + count:offset + count + 1] != b"\n":
            raise ImpactError("Git returned an incomplete source blob.")
        sources[oid] = source_bytes(content)
        offset += count + 1
    files = {}
    for path, oid in candidates.items():
        if oid in sources:
            files[path] = sources[oid]
        else:
            excluded[path] = "file_size_limit"
    return Snapshot(ref, files, excluded)


def tree(root: Path, ref: str) -> Snapshot:
    result = {}
    for row in git(root, "ls-tree", "-r", "-z", ref).split(b"\0"):
        if row:
            meta, path = row.split(b"\t", 1)
            mode, _, oid = meta.split()
            result[path_string(path)] = (mode, oid)
    return blob_snapshot(root, ref, result)


def index(root: Path) -> dict[str, tuple[bytes, bytes]]:
    result = {}
    for row in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if row:
            meta, raw = row.split(b"\t", 1)
            mode, oid, stage = meta.split()
            if stage != b"0":
                raise ImpactError("Resolve unmerged Git index entries before comparing changes.")
            result[path_string(raw)] = (mode, oid)
    return result


def worktree(root: Path, entries: dict[str, tuple[bytes, bytes]]) -> Snapshot:
    paths = set(entries)
    paths.update(path_string(path) for path in
                 git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0") if path)
    files, excluded = {}, {}
    total = 0
    for name in sorted(paths):
        if not language(name):
            continue
        path = safe_path(root, name)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(metadata.st_mode) or path.resolve() != path:
            excluded[name] = "non_regular_file"
            continue
        if metadata.st_size > MAX_FILE_BYTES:
            excluded[name] = "file_size_limit"
            continue
        with path.open("rb") as handle:
            content = handle.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES:
            excluded[name] = "file_size_limit"
            continue
        total += len(content)
        if len(files) == MAX_SOURCE_FILES or total > MAX_SOURCE_BYTES:
            raise ImpactError("Comparison exceeds the source size or file count limit.")
        files[name] = source_bytes(content)
    return Snapshot("worktree", files, excluded)


def comparison(root: Path, scope: str, base: str | None) -> tuple[Snapshot, Snapshot, list[dict]]:
    if scope not in SCOPES or (scope == "compare") != bool(base):
        raise ImpactError("Choose unstaged, staged, all, or compare with --base.")
    args = []
    if scope == "compare":
        ref = git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip().decode()
        head = git(root, "rev-parse", "--verify", "HEAD").strip().decode()
        ancestor = git(root, "merge-base", ref, head).strip().decode()
        before, after = tree(root, ancestor), tree(root, head)
        args = [ancestor, head]
    else:
        entries = index(root)
        if scope == "unstaged":
            before = blob_snapshot(root, "index", entries)
        else:
            head = git(root, "rev-parse", "--verify", "HEAD^{tree}").strip().decode()
            before = tree(root, head)
            args = ["--cached", head] if scope == "staged" else [head]
        after = blob_snapshot(root, "index", entries) if scope == "staged" else worktree(root, entries)
    changes = changed_paths(root, args, before, after)
    return before, after, changes


def changed_paths(root: Path, args: list[str], before: Snapshot, after: Snapshot) -> list[dict]:
    fields = iter(git(root, "diff", "--name-status", "-z", "--no-ext-diff", "--no-textconv",
                      "--find-renames", "--diff-filter=ADMRTUXB",
                      *args, "--").split(b"\0"))
    pairs = {}
    for code in fields:
        if not code:
            break
        path = path_string(next(fields))
        old = None if code.startswith(b"A") else path
        new = None if code.startswith(b"D") else path
        if code.startswith(b"R"):
            new = path_string(next(fields))
        pairs[(old, new)] = code.decode("ascii")

    # Git's unstaged diff excludes untracked files, including moved files.
    old_only, new_only = defaultdict(list), defaultdict(list)
    for path in before.files.keys() - after.files.keys():
        old_only[before.files[path].digest].append(path)
    for path in after.files.keys() - before.files.keys():
        new_only[after.files[path].digest].append(path)
    for digest in old_only.keys() & new_only.keys():
        if len(old_only[digest]) == len(new_only[digest]) == 1:
            old, new = old_only[digest][0], new_only[digest][0]
            if (old, None) in pairs and not any(p[1] == new and p[0] is not None for p in pairs):
                pairs.pop((old, None))
                pairs.pop((None, new), None)
                pairs[(old, new)] = "R100"

    reported = {path for pair in pairs for path in pair}
    for path in (after.files.keys() | after.excluded.keys()) - reported:
        if path not in before.files and path not in before.excluded:
            pairs[(None, path)] = "A"
    return [{"old_path": old, "new_path": new, "status": pairs[old, new]}
            for old, new in sorted(pairs, key=lambda p: (p[1] or p[0], p[0] or ""))]
