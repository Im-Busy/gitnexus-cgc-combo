# Change Impact Verification

11/12/2026 · CodeGraphContext 0.6.15 · Relate 1.5.0 · MCP SDK 2.3.0

## Source Preview

This preview is distributed through GitHub. The existing PyPI 0.1.0 and npm
0.1.1 packages do not include `combo-impact`. The legacy setup remains
available while migration and compatibility checks continue.

The [migration checks](#migration-checks) report the 89-test preview suite.
The 67-test and wheel results below describe an earlier trial.

## Results

| Check | Observed result |
| --- | --- |
| Windows x64, Python 3.14.6 | **67 tests passed** from the locked source environment. |
| Debian 12 x86-64 container, Python 3.11.18 | **67 tests passed** from a clean locked install. |
| Static caller fixtures | **10 of 10 distinct expected caller edges**, with zero unexpected edges across four Python, TypeScript, and JavaScript fixture comparisons. |
| CLI and MCP | A real stdio client initialized the server, discovered both tools, refreshed the graph, and returned the same structured result as the CLI. |
| Installed wheel on Windows | The wheel detected **7 explicit call sites on each side** of an edit to `load_matrix` in this repository. Each returned path and call line matched the source. The legacy `combo-setup --list-platforms` entry point also worked from the wheel. |

## Method

The automated suite runs with `uv run --locked python -m pytest -q --tb=short`.
The Linux run installed Git and used `uv sync --locked` followed by
`uv run --no-sync python -m pytest -q --tb=short`. Both runs exited `0` and
reported an AnyIO pytest plugin deprecation warning.

The fixture tests use real Git repositories and CGC graphs. Each edge assertion
checks snapshot side, changed file, traversal depth, caller, and callee.
Four expected edges come from a modified Python function with an aliased
import and a same-name decoy. Two come from a modified TypeScript function with
a same-name decoy. Two come from a JavaScript import with a shadowed parameter
in the caller file. Two come from the before snapshot of a deleted Python
function. The same call counts once per snapshot. The suite also checks Git
scope selection, rename detection, stale generations, failed refresh recovery,
and CLI/MCP parity.

The wheel trial used a disposable checkout of
`4de4b869eabc9a6f9a082ed37a2ee9627430b1e8`. The edit assigned the return value of
`json.load(f)` to a local variable in `src/config_gen.py::load_matrix` before
returning it. The tool indexed six eligible source files per snapshot and
returned two anchors. The depth-one report contained the six calls in
`src/config_gen.py` and the module-level call at `tests/test_config_gen.py:23`
on both sides. The wheel installed for this trial had SHA-256
`2646426b314a2b4e04789a4ec8bb5c6f2484c86111a74b2b9d352ec459b8e4b9`.

```sh
combo-impact --repo /path/to/disposable-checkout refresh
combo-impact --repo /path/to/disposable-checkout impact --depth 1
```

## Installation and Coverage

The clean Debian 12 trial with Python 3.13.18 stopped during dependency
installation. CGC requires `falkordblite==0.9.0` on that path, and the source
build needed `gcc`, which the slim image lacked. Use the tested Python 3.11
path for that image.

The caller counts cover static call edges in the listed comparisons. Dynamic
dispatch, broader language coverage, and large-repository performance remain
unmeasured. Reports flag missing coverage and output limits.

## Migration Checks

- Windows Python 3.14.6 passed 89 tests in 425.54 seconds with
  `uv run --locked python -m pytest -q --tb=short`. Debian 12 Python 3.11
  passed 89 tests in 124.55 seconds with `uv sync --locked --quiet` followed
  by `uv run --no-sync python -m pytest -q --tb=short`. Both exited 0
  and reported one AnyIO pytest plugin deprecation warning. Both set
  `COMBO_TYPESCRIPT_TEST_PACKAGE` to an installed TypeScript 5.9.3 package.
- The watcher rejects competing refreshes for the same state directory,
  including refreshes that request another Git scope. Snapshot restores use
  the same writer lease.
- A refresh process was killed after writing the replacement pointer and
  before atomically publishing it. While the writer held the lock, a separate
  CLI status reader saw the previous generation and an impact reader reported
  the index was busy. After the kill, the previous impact result was readable
  and the next refresh published an equivalent result under a new generation.
- Process search ranked the labelled caller first on two Python tasks where
  plain name search ranked neither first. Both tasks informed the ranking
  rule. Trace tests cover TypeScript import disambiguation and expired
  expansion handles.
- The generation reports Tree-sitter coverage and bounded examples of
  unresolved calls reported by CGC. The fixture verifies a missing symbol
  in an indexed Python module.
- OpenCode v2 registration fixtures passed preview, repeat application,
  conflict refusal, and removal of the managed server. Registration preserves
  flat legacy entries and removes empty wrappers when rolling back. JSONC
  fixtures cover comments, trailing commas, CRLF, and byte-for-byte rollback.
  OpenCode 2.4.2 connected after registration set protocol `2026-07-28`.
  The host API retained the disabled legacy entry. A local scripted provider
  invoked `combo_status` through OpenCode after connection and received
  `status: unavailable` and `generation: null` for a fresh state directory.
  Unregister restored the original file bytes and removed the combined
  server from the running host's list. An immediate standalone session
  attempted the call before the server appeared in its tool registry.
- The unused-code check returned a deliberately unused function and an
  installed-entry-point declaration with no static caller. It excluded
  a statically called function. Review candidates against entry-point
  declarations before removing any code.

## Retrieval Trial

The trial used a separate Windows checkout of `4de4b86`. Each task asked for
direct callers within `src/config_gen.py`. The five queries and expected
callers were labelled from the source before running `combo-impact refresh`
and `combo-impact search QUERY --limit 3` with and without `--process`.

| Query | Labelled callers |
| --- | --- |
| `generate_server_entry` | `generate_mcp_config` |
| `merge_into_existing` | `write_mcp_config` |
| `validate_platform` | `main` |
| `write_mcp_config` | `cmd_setup`, `main` |
| `generate_mcp_config` | `main`, `write_mcp_config` |

| Ranking | Mean precision at 3 | Mean recall at 3 | Median output bytes | Median CLI time |
| --- | ---: | ---: | ---: | ---: |
| Name search | 0% | 0% | 914 | 4,445 ms |
| Process search | 6.7% | 20% | 6,745 | 4,579 ms |

Process search returned `main` for `validate_platform`, recovering one of the
seven labelled callers across the five tasks. Times include process startup
and represent one sample per query and mode while test suites were running.

On those same tasks, GitNexus 1.6.9 `query QUERY --limit 3` returned four
labelled callers among the first three `process_symbols` per query. Using
three result slots per task gives 26.7% mean precision and 80% mean recall.
Median response size was 4,705 bytes and median CLI time was 13,373 ms.
The runs used the default index without embeddings. A Windows process-tree
memory trial sampled the sum of process and descendant working sets every
50 ms. The largest samples across the five queries were 60.38 MiB for name
search, 61.70 MiB for process search, and 133.00 MiB for standalone CGC
`analyze callers QUERY`. CGC's first three rendered rows contained all seven
labelled names, though its table shortened paths and repeated callers for
separate call sites. Its median response was 1,887 bytes in 4,475 ms.
GitNexus returned short fallback results in the instrumented run, so its
memory readings are excluded from the comparison.

## Rename Preview

The TypeScript 5.9.3 fixture covers overloads, a direct import, an aliased
import, namespace access, and a same-name decoy. The compiler returned ten
locations for eight distinct edits. The preview returned all eight, included
their source hashes, and left the worktree clean. It refused a name collision,
a stale generation, and a computed reference with compiler diagnostic 7053.
The wheel contains the TypeScript runner.

## Legacy Graph Migration

The original kit's lockfile uses CGC 0.4.11. On a two-file Python fixture,
its Kuzu index exported a bundle containing a `CALLS` edge.
CGC 0.6.15 `bundle load` exited 0 on Relate, but `analyze callers target`
returned `No callers found for 'target'`. A clean CGC 0.6.15 index of the same
source returned `Total: 1 caller(s)`. Bundle import therefore failed the
query-equivalence check. Existing graph stores were outside the trial.

## Pending Cutover

| Item | Requirement |
| --- | --- |
| Host coverage | OpenCode 2.4.2 connection, one tool call, and rollback passed. Verify tool availability at cold start and exercise the remaining legacy host configurations before cutover. |
| Retrieval evaluation | Set acceptance thresholds before a wider held-out evaluation. Process search recovered one labelled caller in the five-task trial. |
| Semantic rename | The read-only preview covers self-contained TypeScript fixtures. Broader language and project support needs equivalent binding evidence. Apply requires its own stale-source and rollback checks. |
| Legacy graph migration and release | Verify caller preservation from CGC 0.4.11/Kuzu to CGC 0.6.15/Relate before moving an existing graph. The current combined importer accepts the pinned format and CGC version. Complete host and capability parity and restore the project license record before retiring the dual-server kit or replacing the GitHub branch. |
