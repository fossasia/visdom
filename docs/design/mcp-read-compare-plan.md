<!-- SPDX-License-Identifier: Apache-2.0
     https://www.apache.org/licenses/LICENSE-2.0 -->

# Read and compare implementation plan

Build the [read-only MCP interface](mcp-read-compare.md) in four reviewable changes. The Visdom server owns the data and workspace checks. The local command configures one connection and translates six tool calls into ordinary Visdom reads.

## 1. Compact run results

- [x] Add unit cases in `py/tests/unit/experiment_read_views.py`. Give `baseline` loss values `[0.41, 0.24]` and `tuned` values `[0.18, 0.31]` at steps 10 and 20. Ascending `last` must select `baseline` at step 20. Ascending `min` must select `tuned` at step 10. Also cover tied, missing and non-finite values, absent steps, empty histories and an unknown run ID. Place a historical winner outside the latest-value shortlist and verify each answer names its actual comparison set.
- [x] In `py/visdom/experiments/read_views.py`, project stored experiments to list rows, one-run details, comparison rows or a single-metric page. Reuse the query field resolution in `query.py` and field comparisons in `compare.py`. Compact comparisons return settings, tags and latest metric differences plus the requested ranking. Compute each ranked value from the full history of the selected run and return its recorded evidence.
- [x] Enforce the row and point limits from the design and a 64 KiB UTF-8 JSON data budget per successful compact reply, before the MCP envelope. Shorten a page with `next_offset` pointing to the first item left out. An oversized single row or indivisible comparison returns `result_too_large`. Test a multibyte string at the boundary and concatenation of successive pages.
- [x] Verify with `python -m pytest py/tests/unit/experiment_read_views.py py/tests/unit/experiment_store.py py/tests/test_experiment_compare.py`.

## 2. Expose the four read paths

- [x] Add contract tests in `py/tests/integration/compact_reads.py`. A request with `view="summary"` returns compact data. A search or comparison using the existing request shape still returns the full experiment. Test viewer access, an unknown ID, and an empty workspace before and after every read.
- [x] Extend the search, compare and environment-state handlers in `py/visdom/server/handlers/web_handlers.py`. Add the authenticated history route in `py/visdom/server/app.py` and describe the data reads plus the new `/health` header in `openapi.yaml`. The compact comparison accepts `env_ids` with 1–10 entries, allowing a single-run lookup. Apply `@check_auth` to every new data method.
- [x] In `py/visdom/server/handlers/compact_reads.py`, specialize the existing base handler’s workspace binding only for the three compact operations and the history handler, after normal workspace resolution. Use `WorkspaceEnvManager.loaded_space()` or `workspace_storage()`. Leave a disk-only view unregistered. Test a first read before the workspace directory exists, a saved workspace lacking `main`, and an ordinary write arriving during or after a first read. Assert that the read creates zero environment files and that the writer's data remains visible.
- [x] For `/env_state`, use `eid`, optional `win`, optional `trace_index` and paging. Project window IDs, titles and types from the live environment, loading a saved environment on demand. Only a selected numeric trace returns x/y points. Exercise an unsaved line, an evicted environment, a duplicated trace name and an image pane. An unknown environment or window returns an error without creating one.
- [x] Verify with `python -m pytest py/tests/integration/compact_reads.py py/tests/integration/experiment_search.py py/tests/integration/workspace_routing.py py/tests/integration/window_types.py`.

## 3. Connect and package the local command

- [x] In `py/tests/unit/mcp_reader.py`, record every HTTP request. Startup and tool discovery must produce zero. The first data call checks `/health` for `X-Visdom-Read-Version: 1` once, then uses the operation's configured route and fields. Cover an older healthy server missing the header, a wrong base URL, a valid key with an unknown workspace on a data request, and a refused key or workspace returning 401 or 403. Assert the distinct diagnostics from the design.
- [x] Add `py/visdom/mcp/reader.py` for the fixed server URL, credentials, timeouts and typed read requests. Reuse `_KeySession` without constructing `Visdom()`. Keep blocking HTTP off the protocol loop and serialize access to the session. Allow anonymous reads only on loopback. Require HTTPS and a workspace key for remote access. Preserve the base-path prefix and reject redirects. Test local reads, refusal by a password-protected server and workspace access through `/vis/`.
- [x] In `py/visdom/mcp/server.py` register the six named tools and mark each read-only. Expose structured results and a concise text representation. Add the package initializer, the `mcp` extra and the `visdom-mcp` console entry in `setup.py`. Load the optional [Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk) inside the command. Keep ordinary `import visdom` usable with the base install.
- [x] Start the installed command over stdio in `py/tests/integration/mcp_stdio.py`. List the six tools, call each against a temporary Visdom instance, and check that stdout carries only protocol messages. Verify in both a base-install environment and an extra-enabled environment. Run the stdio suite explicitly with the extra installed.

## 4. Prove workspace isolation and measure cost

- [x] Use the resolver fixture in `py/tests/integration/workspace_routing.py` with two workspaces, each holding a run named `baseline` with different loss values. Search, history, pane inspection and comparison must return the configured workspace's values. An out-of-scope key must fail. Verify the same calls with a viewer key through a disposable visdom-dev gateway serving this branch under `/vis/`.
- [x] Extend the measurements alongside `example/benchmarks/experiment_scan.py`. Compare full and compact replies on the same 100 runs with 1,000 observations each. Report server CPU time, uncompressed reply bytes and peak process memory for one and four simultaneous readers. Include a top-ten search, a two-run comparison and one page of a long curve. Check that point count increases leave summary reply size independent of history length for fixed displayed values.
- [x] Add local and hosted examples to `README.md`, including creating separate connections for different workspaces. Run the unit gate with `python -m pytest -m unit`, then the compact-read, stdio and workspace integration suites. Put module-level `pytestmark` declarations on the new test files.
