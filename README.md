# Code Intelligence Bootstrap Kit

GitNexus + CGC combines agent workflow documents with a Python MCP configuration
generator and setup command. GitNexus and the Python `codegraphcontext` package
provide the graph tools; this repository provides configuration data, command
prompts, and reference skills.

## Current Setup Blocker

In the public source reviewed on November 7, 2026,
[`platforms/matrix.json`](platforms/matrix.json) contains an extra closing brace
before `gitnexus_server` and is not valid JSON. The generator loads that file
with `json.load`, so configuration, platform listing, and setup cannot complete
until the registry receives a code fix. Commands below describe the implemented
interface, not a verified working installation.

## What Is Implemented

| Component | Scope |
| --- | --- |
| [`src/config_gen.py`](src/config_gen.py) | Detect project markers, generate MCP JSON, add missing server entries, and attempt indexing with `setup` |
| [`platforms/matrix.json`](platforms/matrix.json) | 18 textual platform definitions across three JSON families, including legacy Kilo and separate Copilot CLI/VS Code entries |
| [`cli.js`](cli.js) | npm launcher that tries uv, then Python, to run the generator |
| [`AGENTS.md`](AGENTS.md) | Agent provisioning procedure, including steps the CLI does not implement |
| [`skills/`](skills/) and [`commands/`](commands/) | Workflow references and agent command prompts |

The setup subcommand attempts `gitnexus analyze --embeddings --skills` through
npx and `cgc index` through uv. It does not itself start a watcher, inject the
kit's instructions, or copy its skills. Those steps belong to the agent
procedure. Written instructions do not guarantee that an agent will follow a
workflow or that an edit is correct.

GitNexus and CodeGraphContext expose their own tools and resources. Available
commands, tool names, language coverage, and behavior depend on upstream
versions. This repository does not fix an MCP tool count.

## Setup From Source

Use a separate checkout to inspect the kit before applying it to a project:

```bash
git clone --depth 1 --single-branch --branch public https://github.com/Im-Busy/gitnexus-cgc-combo.git
cd gitnexus-cgc-combo
```

The Python project requires Python 3.10 or later and declares
`codegraphcontext>=0.4.11`. The npm wrapper declares Node.js 18 or later.
Generated server commands also require npx and uv on the MCP host's PATH;
GitNexus is fetched through npx rather than bundled here. Git is needed for
GitNexus project analysis. Check dependency support in the target environment.

After the registry defect is fixed, the source interface is:

```bash
uv sync

# Preview one platform's JSON. Replace both paths with absolute paths.
uv run combo-setup --platform cursor --project-path /path/to/project --cgc-path /path/to/gitnexus-cgc-combo --print

# Write configuration for detected markers without running indexers.
uv run combo-setup setup /path/to/project --cgc-path /path/to/gitnexus-cgc-combo --skip-index
```

The CGC path must identify an environment where `uv run cgc mcp` resolves the
installed Python package. Omitting `--cgc-path` leaves the literal
`<CGC_INSTALL_PATH>` in output; the generator does not discover a global install.

Review generated files before loading them. Existing server entries are kept
by name, including stale entries, while JSON formatting changes when a merge
adds entries. JSONC comments are not supported.

See the [setup guide](docs/SETUP_GUIDE.md) and
[configuration reference](docs/MCP_CONFIGS.md) for limitations.

## Platform Definitions

The registry's 18 entries are configuration targets, not an end-to-end
compatibility certification. Its families are `mcpServers` (14 entries),
`mcp` (3), and `servers` (1).

Windsurf and Augment use printed configuration for manual integration.
Copilot CLI has no detection markers and requires explicit selection.
Several hosts share `.mcp.json` in this registry; confirm each host's native
format and discovery location before use. The Codex entry's `.mcp.json` output
does not establish native Codex MCP compatibility. There is no TOML writer.

Kilo configuration and skill files remain as legacy code support. Kilo is
retired from the recommended setup path. Python path handling alone does not
verify hosts, dependencies, indexing, or watchers on Windows, macOS, and Linux.

## Agent Commands

`/combo-setup`, `/combo-diagnose`, and `/combo-uninstall` are Markdown command
prompts. Discovery depends on the host loading their files; they are not
universal built-in slash commands or Python CLI subcommands. Only setup is a
Python subcommand. The Python console command is `combo-setup`; the npm command
is `gitnexus-cgc-combo`.

The [tool reference](docs/TOOL_REFERENCE.md) distinguishes kit entry points
from upstream tools. The [design rationale](docs/DESIGN_RATIONALE.md) records
earlier decisions and deferred ideas.

## License

The package manifests declare MIT. This public snapshot has no top-level
`LICENSE` file; metadata alone does not supply the missing license text.
GitNexus and CodeGraphContext have separate upstream licenses.
