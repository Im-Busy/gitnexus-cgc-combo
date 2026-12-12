"""Manage an explicit OpenCode v2 registration for the combined server."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock, Timeout

from .git_snapshot import ImpactError


SERVER = "combo_impact"


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ImpactError("OpenCode configuration contains duplicate keys.")
    return result


def _edit_jsonc(source: str, path: tuple[str, ...], value, document: dict, *, remove: bool) -> str:
    import json5
    from json5.dumper import ModelDumper
    from json5.loader import ModelLoader
    from json5.model import DoubleQuotedString, Identifier
    from json5.tokenizer import tokenize

    def property_index(node, name):
        for index, key in enumerate(node.keys):
            if (key.name if isinstance(key, Identifier) else json5.loads(key.raw_value)) == name:
                return index
        raise ImpactError("Could not locate the managed JSONC setting.")

    model = json5.loads(source, loader=ModelLoader())
    node = model.value
    for part in path[:-1]:
        node = node.values[property_index(node, part)]
    name = path[-1]
    if remove:
        index = property_index(node, name)
        del node.keys[index]
        del node.values[index]
        if not node.keys:
            node.trailing_comma = None
    else:
        key = DoubleQuotedString(characters=name, raw_value=json.dumps(name))
        addition = json5.loads(json.dumps(value), loader=ModelLoader()).value
        addition.wsc_before.append(" ")
        node.keys.insert(0, key)
        node.values.insert(0, addition)
    updated = json5.dumps(model, dumper=ModelDumper())
    if json5.loads(updated) != document:
        raise ImpactError("Could not preserve the OpenCode configuration.")
    def comments(text):
        return [token.value for token in tokenize(text) if "COMMENT" in token.type]

    if comments(source) != comments(updated):
        raise ImpactError("The edit would remove JSONC comments. Move them outside the managed entry.")
    return updated


def registration(config: Path, repo: Path, executable: Path, state: Path,
                 *, remove: bool, apply: bool) -> dict:
    """Preview or apply an exact, idempotent registration change."""
    if config.name not in {"opencode.json", "opencode.jsonc"} or not config.parent.is_dir():
        raise ImpactError("Choose an opencode.json or opencode.jsonc in an existing directory.")
    if not executable.is_absolute() or not executable.is_file():
        raise ImpactError("Choose the absolute path to the installed combo-impact executable.")
    if config.is_symlink():
        raise ImpactError("Choose a regular configuration file.")
    previous_entry = {"type": "local", "command": [
        str(executable), "--repo", str(repo), "--state-dir", str(state), "mcp",
    ]}
    entry = {**previous_entry, "protocol": "2026-07-28"}

    def update():
        source = config.read_bytes().decode("utf-8") if config.exists() else "{}\n"
        jsonc = config.suffix == ".jsonc"
        if jsonc:
            import json5

            document = json5.loads(source, object_pairs_hook=_unique_object)
        else:
            document = json.loads(source, object_pairs_hook=_unique_object)
        if not isinstance(document, dict):
            raise ImpactError("OpenCode configuration must be an object.")
        mcp = document.get("mcp", {})
        if not isinstance(mcp, dict):
            raise ImpactError("Expected an OpenCode MCP object.")
        servers = mcp.get("servers", {})
        if not isinstance(servers, dict):
            raise ImpactError("Expected an OpenCode v2 servers object.")
        if SERVER in mcp or (SERVER in servers and servers[SERVER] not in (entry, previous_entry)):
            raise ImpactError("The combo_impact entry belongs to a different setup.")
        changed = (SERVER in servers) if remove else (servers.get(SERVER) != entry)
        if changed:
            path = ("mcp", "servers", SERVER)
            value = entry
            if remove:
                del servers[SERVER]
                if not servers:
                    del mcp["servers"]
                    path = ("mcp", "servers")
                if not mcp:
                    del document["mcp"]
                    path = ("mcp",)
            else:
                if "mcp" not in document:
                    path, value = ("mcp",), {"servers": {SERVER: entry}}
                elif "servers" not in mcp:
                    path, value = ("mcp", "servers"), {SERVER: entry}
                elif SERVER in servers:
                    path, value = (*path, "protocol"), entry["protocol"]
                servers[SERVER] = entry
                mcp["servers"] = servers
                document["mcp"] = mcp
            updated = (_edit_jsonc(source, path, value, document, remove=remove)
                       if jsonc else json.dumps(document, indent=2) + "\n")
            if apply:
                with NamedTemporaryFile(mode="wb", dir=config.parent, delete=False) as stream:
                    stage = Path(stream.name)
                    stream.write(updated.encode("utf-8"))
                try:
                    stage.replace(config)
                finally:
                    stage.unlink(missing_ok=True)
        return {"status": "applied" if changed and apply else "preview" if changed else "unchanged",
                "operation": "remove" if remove else "register", "config": str(config),
                "server": SERVER, "entry": entry}

    if not apply:
        return update()
    try:
        with FileLock(str(config.with_suffix(".combo.lock")), timeout=2):
            if config.is_symlink() or (config.exists() and not config.is_file()):
                raise ImpactError("Choose a regular configuration file.")
            return update()
    except Timeout as exc:
        raise ImpactError("The configuration is busy.") from exc
