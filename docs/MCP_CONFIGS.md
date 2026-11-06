# MCP Configuration Reference

This page describes the public checkout's data and generator.
[`platforms/matrix.json`](../platforms/matrix.json) is invalid JSON in the
November 7, 2026 snapshot. Its 18 textual platform definitions are listed
for review; the generator cannot load them until a code fix.

## Registry Targets

Paths are relative to the target project unless marked manual. They describe
registry output, not independently verified host discovery paths.

| Platform ID | Family | Registry destination |
| --- | --- | --- |
| `claude-code` | `mcpServers` | `.mcp.json` |
| `cursor` | `mcpServers` | `.cursor/mcp.json` |
| `cline` | `mcpServers` | `.cline/mcp.json` |
| `roo-code` | `mcpServers` | `.roo/mcp.json` |
| `continue` | `mcpServers` | `.continue/mcpServers/gitnexus-cgc.json` |
| `windsurf` | `mcpServers` | Printed for manual host settings |
| `augment` | `mcpServers` | Printed for manual host settings |
| `copilot-cli` | `mcpServers` | `.mcp.json`; explicit selection required |
| `codex` | `mcpServers` | `.mcp.json`; native compatibility not established |
| `factory` | `mcpServers` | `.mcp.json` |
| `gemini` | `mcpServers` | `.mcp.json` |
| `hermes` | `mcpServers` | `.mcp.json` |
| `mastracode` | `mcpServers` | `.mcp.json` |
| `pi` | `mcpServers` | `.mcp.json` |
| `opencode` | `mcp` | `opencode.json` |
| `kiro` | `mcp` | `kiro.json`; confirm native host format |
| `copilot-vscode` | `servers` | `.vscode/mcp.json` |
| `kilo` | `mcp` | `.kilo/kilo.json`; legacy code support only |

There are 14 `mcpServers` entries, three `mcp` entries, and one `servers` entry.
Copilot CLI's empty `detection_markers` list prevents automatic detection;
the fallback described in its note is not implemented. OpenCode detection
checks `opencode.json` and `.opencode/`, not `opencode.jsonc`. The parser has
no TOML or YAML writer.

## Server Templates

All families launch GitNexus with `npx -y gitnexus@latest mcp` and the Python
CodeGraphContext package with `uv run cgc mcp`. The kit does not bundle either
server implementation.

| Family | Wrapper | Command representation | CGC directory key |
| --- | --- | --- | --- |
| `mcpServers` | `mcpServers` | String `command` plus `args` | `cwd` |
| `mcp` | `mcp` | `type: local`, one `command` array | `workdir` |
| `servers` | `servers` | `type: stdio`, string `command` plus `args` | `cwd` |

The registry's `mcpServers` shape is:

```json
{
  "mcpServers": {
    "gitnexus": {
      "command": "npx",
      "args": ["-y", "gitnexus@latest", "mcp"]
    },
    "codegraphcontext": {
      "command": "uv",
      "args": ["run", "cgc", "mcp"],
      "cwd": "/path/to/gitnexus-cgc-combo"
    }
  }
}
```

Replace the directory with an absolute path containing an environment where
uv can resolve `cgc`. Without `--cgc-path`, output retains the literal
`<CGC_INSTALL_PATH>`; the generator does not infer a checkout or global install.

## Preview And Merge

After the registry defect is fixed, run from the kit checkout:

```bash
uv run combo-setup --platform cursor --project-path /path/to/project --cgc-path /path/to/gitnexus-cgc-combo --print
```

Remove `--print` to write. Output includes a heading before the JSON.
`--detect` can select several hosts, including legacy markers; review the set.

The generator parses strict JSON, adds missing server names, and serializes
the object with indentation. Existing definitions retain their values;
formatting is not preserved. Existing names are skipped, so rerunning does
not repair outdated commands. Continue's standalone destination uses this
same logic. Windsurf and Augment return a manual-action status with printed
configuration.

Invalid JSON causes an error unless `--force` backs it up as `.bak` and writes
a replacement. Configuration generation does not test host compatibility or
MCP connectivity.
