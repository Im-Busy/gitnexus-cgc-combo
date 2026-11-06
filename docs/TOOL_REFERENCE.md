# GitNexus + CGC Tool Reference

The kit configures external graph tools. It does not implement their MCP
methods, graph algorithms, rename behavior, or language parsers. See the
[current setup blocker](../README.md#current-setup-blocker) before use.

## Kit Entry Points

| Entry | Declared target | Scope |
| --- | --- | --- |
| Python `combo-setup` | `src.config_gen:main` | Configuration flags and a `setup` subcommand |
| npm `gitnexus-cgc-combo` | `cli.js` | Forwards arguments through uv or Python |
| `src/config_gen.py` | Script `main()` guard | Same Python parser |
| `/combo-setup`, `/combo-diagnose`, `/combo-uninstall` | Markdown prompts in `commands/` | Host-dependent agent workflows |

Python configuration flags are `--platform`, `--detect`, `--project-path`,
`--cgc-path`, `--print`, `--force`, and `--list-platforms`. `setup` accepts a
project path, `--cgc-path`, and `--skip-index`. There are no Python `diagnose`,
`uninstall`, or `config` subcommands.

The package name differs from its Python console command. With uvx, an
explicit mapping would be `uvx --from gitnexus-cgc-combo combo-setup ...`;
publication and installation were not verified during this review.

## External Commands Used By The Kit

| Location | External command |
| --- | --- |
| GitNexus MCP template | `npx -y gitnexus@latest mcp` |
| CGC MCP template | `uv run cgc mcp` |
| `setup` GitNexus indexing | `npx gitnexus analyze --embeddings --skills` |
| `setup` CGC indexing | `uv run cgc index <absolute-project-path>` |

These are subprocess definitions, not successful runtime checks. The CGC
dependency is Python `codegraphcontext`. GitNexus resolves from npm at use
time. Available methods and flags can change with upstream versions.

## Intended Workflows

Bundled skills describe impact analysis, symbol context, search, change
detection, refactoring, and graph queries. Use only methods exposed by the
connected server, with a current index and review of results. Instruction
text and graph-assisted rename do not guarantee edit correctness. Exact tool
counts and upstream CLI inventories are not established by this implementation.

The [configuration reference](MCP_CONFIGS.md) documents registry targets,
manual integration, and unverified host formats.
