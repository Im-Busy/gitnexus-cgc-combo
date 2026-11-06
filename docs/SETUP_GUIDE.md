# Setup Guide

The kit provides an MCP JSON generator, an indexing setup command, and a
separate agent provisioning procedure. Read the
[current setup blocker](../README.md#current-setup-blocker) first: the public
registry is invalid JSON, so the generator needs a code fix before use.

## Requirements

| Requirement | Use |
| --- | --- |
| Python 3.10 or later | Run the generator and Python `codegraphcontext` dependency |
| uv | Resolve the Python project and run generated `uv run cgc mcp` commands |
| Node.js and npx | Fetch and run GitNexus; the npm wrapper declares Node.js 18 or later |
| Git | Analyze a Git project with GitNexus |
| Network access | Fetch dependencies and npm packages when uncached |

The npm wrapper does not replace Python. `uv sync` installs this checkout's
declared Python dependencies; check upstream operating-system support first.

## Inspect The Checkout

```bash
git clone --depth 1 --single-branch --branch public https://github.com/Im-Busy/gitnexus-cgc-combo.git
cd gitnexus-cgc-combo
```

Keep this checkout separate from the target project. Review
[`src/config_gen.py`](../src/config_gen.py),
[`platforms/matrix.json`](../platforms/matrix.json), and the
[agent procedure](../AGENTS.md) before allowing configuration changes.

## Generator Interface

These commands require a repaired registry. They were not executed during the
documentation review.

```bash
uv sync
uv run combo-setup --list-platforms

# Preview. Replace both paths with absolute paths.
uv run combo-setup --platform cursor --project-path /path/to/project --cgc-path /path/to/gitnexus-cgc-combo --print

# Write the selected platform's configuration.
uv run combo-setup --platform cursor --project-path /path/to/project --cgc-path /path/to/gitnexus-cgc-combo
```

`--detect` selects every matching marker. Use `--platform` for one explicit
target, including `copilot-cli`, which has no markers. `--print` emits a
heading followed by JSON; stdout is not a bare JSON document.

The Python package name is `gitnexus-cgc-combo`, but its console command is
`combo-setup`. The npm wrapper forwards arguments to that Python entry point.
The Python parser does not define a `config` subcommand.

## Setup Subcommand

```bash
# Configuration only, for detected platforms:
uv run combo-setup setup /path/to/project --cgc-path /path/to/gitnexus-cgc-combo --skip-index

# Configuration followed by attempts to run both indexers:
uv run combo-setup setup /path/to/project --cgc-path /path/to/gitnexus-cgc-combo
```

`setup` uses marker detection and has no subcommand-level `--platform` option.
It runs both indexers from the target project directory. `--cgc-path` controls
the MCP working directory, not the indexing subprocess's environment. Ensure
that `uv run cgc` can resolve CGC there. Indexing exceptions produce warnings;
the final setup message alone does not prove that either graph exists.

The subcommand does not start a watcher, copy the kit's skills, or inject the
kit's protocol. GitNexus's `--skills` flag belongs to the upstream analyzer.

## Host Integration

The [configuration reference](MCP_CONFIGS.md) lists registry target files.
`auto_mcp` means the generator has a destination, not that the host has passed
a compatibility check. Confirm native formats and discovery locations.

The merge adds missing server names and retains existing values. It rewrites
JSON formatting and rejects JSONC comments. `--force` backs up invalid JSON
to `.bak` and replaces it; inspect the original before considering this option.

Omitting `--cgc-path` leaves `<CGC_INSTALL_PATH>` in configuration. Supply an
absolute directory where uv can run CGC. Windsurf and Augment require manual
host settings integration.

## Agent Procedure

The Markdown `/combo-setup`, `/combo-diagnose`, and `/combo-uninstall` prompts
depend on host discovery. The AGENTS.md procedure requests installation,
configuration, indexing, watching, instruction edits, skill copying, and
verification; the CLI performs only part of it. Instruction text does not
enforce behavior.

Kilo files remain legacy references, outside the recommended setup path.
No end-to-end host or operating-system checks accompanied this documentation
review.
