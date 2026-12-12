# GitNexus + CodeGraphContext

> **Source preview:** `combo-impact` is available from this checkout. The
> legacy setup kit remains available; migration parity is not yet verified.

`combo-impact` uses CodeGraphContext to map a Git comparison to changed
functions and their upstream callers. The CLI and stdio MCP server return the
same JSON, including before and after source locations, call sites, and coverage.

## Change Impact

From this project's checkout, install the dependencies and select the Git
repository you want to inspect:

```sh
uv sync --locked
uv run --locked combo-impact --repo /path/to/repo refresh
uv run --locked combo-impact --repo /path/to/repo impact --depth 3
```

Use these arguments on both `refresh` and `impact`:

| Scope | Comparison |
| --- | --- |
| `--scope all` (default) | HEAD to working tree, including eligible untracked files |
| `--scope staged` | HEAD to Git index |
| `--scope unstaged` | Git index to working tree, including eligible untracked files |
| `--scope compare --base REF` | Merge base with `REF` to committed HEAD |

The tool indexes Python, TypeScript and JavaScript source (`.py`, `.ts`, `.js`)
with CGC and Relate. It reports function anchors and static call edges up to
the requested depth. Before and after anchors count separately. Reports mark
unsupported changes, missing source coverage and result limits. A stale
comparison requires a refresh. Tree-sitter can download a grammar on first use.

State lives under the worktree's Git directory in `combo-impact/`. Use
`--state-dir` to choose a dedicated directory. Each refresh publishes one
generation for the chosen comparison. The database retains indexed source text.

See [verification results](docs/VERIFICATION.md) for tested Python versions,
caller counts, and the Linux installation requirement.

### MCP

Start the stdio server with `combo-impact --repo /path/to/repo mcp`. Configure
your client to launch that command with the installed executable's absolute
path. Call `combo_refresh` with the desired `scope` and optional `base`, then
call `combo_impact` with the same selection and an optional `depth` from 1 to 8.
The server uses the repository selected at launch. `combo_status` reports
whether the selected generation is current.

The CLI also provides `combo-impact status` and an opt-in foreground
`combo-impact watch`. The MCP server does not expose a watcher. Stop the CLI
watcher before another writer refreshes or imports a snapshot into the same
state directory.

Use `search QUERY --process` (MCP `combo_search` with `process: true`) to rank
functions that call matching code. Each result includes the matched function
and the arguments for `combo_trace`. The expansion applies to the generation
that produced it.

The CLI `register` and `unregister` commands preview changes to an explicit
OpenCode v2 `opencode.json` or `opencode.jsonc`. Pass `--executable` with the
absolute path to `combo-impact` and use `--apply` to write the change. These
commands preserve legacy server entries and JSONC comments. They are not MCP
tools. See the
verification report for host trial status.

`rename-preview PATH LINE COLUMN NAME --typescript PACKAGE_PATH` previews
verified TypeScript identifier edits in the current generation. Use a
self-contained `.ts` project and the absolute path to an installed TypeScript
5.9.3 package. Coordinates use UTF-16, with one-based lines and columns and
zero-based offsets. The preview includes source hashes and checks the edited
bindings in memory. Projects with JavaScript, a `tsconfig`, unresolved
references, or computed access are outside this preview's scope.

## Legacy Setup

| Component | Scope |
| --- | --- |
| [`src/config_gen.py`](src/config_gen.py) | Detect project markers, generate MCP JSON, add missing server entries, and attempt indexing with `setup` |
| [`platforms/matrix.json`](platforms/matrix.json) | 18 platform definitions across three JSON families, including legacy Kilo and separate Copilot CLI/VS Code entries |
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

### Run the Setup Generator

Use a separate checkout to inspect the kit before applying it to a project:

```bash
git clone --depth 1 --single-branch --branch public https://github.com/Im-Busy/gitnexus-cgc-combo.git
cd gitnexus-cgc-combo
```

The Python project requires Python 3.10 or later and pins CodeGraphContext
`0.6.15`. The npm wrapper declares Node.js 18 or later.
Generated server commands also require npx and uv on the MCP host's PATH;
GitNexus is fetched through npx rather than bundled here. Git is needed for
GitNexus project analysis. Check dependency support in the target environment.

From the checkout, install the Python dependencies and preview the configuration:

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
