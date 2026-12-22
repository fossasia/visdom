<!-- SPDX-License-Identifier: Apache-2.0
     https://www.apache.org/licenses/LICENSE-2.0 -->

# Read and compare with Visdom MCP

A researcher should be able to ask “Between baseline and tuned, which finished with the lowest validation loss? Which reached the lowest value earlier?” and get the run IDs, values and recorded steps behind both answers. A run here is the server-side experiment created by `vis.experiment()` or `vis.log_metrics()` and keyed by environment ID. `RunTracker` recordings have independent IDs and live in local files. A dashboard created with `vis.line()` is readable even if its author never logged an experiment.

## Connection

An MCP client starts the optional `visdom-mcp` command over standard input and output. The command reads one configured Visdom URL over HTTP. It makes its first request when a tool is called. Tool discovery and idle time generate zero requests to Visdom. Diagnostics go to standard error. [MCP stdio transport](https://modelcontextprotocol.io/specification/latest/basic/transports/stdio)

Use `VISDOM_MCP_URL` for the complete base URL. The default `http://localhost:8097` works without credentials when the local server has login disabled. Only loopback connections may omit credentials. The reader rejects nonempty `VISDOM_USERNAME` or `VISDOM_PASSWORD` settings at startup and skips implicit login from `.netrc`. Password-protected standalone servers remain inaccessible through MCP.

Remote connections require HTTPS and both `VISDOM_API_KEY` and `VISDOM_WORKSPACE`. For visdom.dev, set the URL to `https://visdom.dev/vis/`. The reader sends the existing `X-API-KEY` and `X-Visdom-Workspace` headers. Credentials come from process configuration. Tool arguments select data inside that connection. [Hosted setup](https://github.com/fossasia/visdom-dev/blob/main/TESTER_QUICKSTART.md)

The reader verifies TLS certificates, refuses redirects and reports access errors without retrying or attempting a login. It skips the normal `Visdom()` startup call to `/env/<eid>`, which can create an environment.

## Tools

| Tool | Input and result |
| --- | --- |
| `search_runs` | Accept `query`, `sort_by`, `descending`, `offset` and `limit`. Return run IDs, names, status, times and the sort value. Tags, dates and latest metric values use Visdom's existing query semantics. |
| `get_run` | Take one environment ID. Return the tracked run's settings, tags, status and latest metric samples. The run ID is its environment ID. |
| `get_metric_history` | Take an environment ID, metric name, offset and limit. Return that metric's samples in logging order, each with its value, recorded timestamp and optional step. |
| `compare_runs` | Take 1–10 distinct `env_ids`. One ID returns details under `run`. Multiple IDs return shared and differing settings, tags and latest metric values. For ranking, provide `metric`, `statistic` (`last`, `min` or `max`) and `order` (`ascending` or `descending`) together. Return the value, step and timestamp supporting each rank. |
| `list_environments` | Page through the workspace's environment IDs in name order. This includes dashboards containing only plots. |
| `inspect_environment` | Take an environment ID to list its window IDs, titles and types. Add a window ID for its trace names, indices and point counts. Add a trace index to page through a numeric curve's x/y points. Media and other pane types return identifying metadata. A trace with no known sample count returns null for `point_count`. |

For comparisons, `last` means the last logged sample. `min` and `max` consider finite values across the whole recorded history of the named runs. Include those IDs in the result. A historical winner across a sweep requires examining every eligible run, including runs outside the latest-value shortlist. Equal scores share a rank, with ties displayed in input order. For a repeated extreme, return its first occurrence. Identify missing or unusable metrics as unranked. A missing run makes the comparison fail as a whole. Preserve missing steps or timestamps as null. Plot coordinates retain their recorded x value, or null if absent.

## Changes to the Visdom server

| Read request | Proposed behavior |
| --- | --- |
| `POST /experiments/search` and `POST /experiments/compare` | Add optional `view="summary"`. Build compact rows on the storage worker before serializing. The existing response stays available when the field is omitted. A one-ID compact comparison supplies `get_run`. |
| `POST /experiments/history` | An authenticated read taking `eid`, `metric`, `offset` and `limit`. Count offsets within that metric so later appends preserve earlier page positions. |
| `POST /env_state` | Add `view="summary"` to list environments or inspect an existing environment, window or trace. Return only the selected page. Keep the bridge's request bodies limited to these read operations. |

The three POST routes above that accept `view="summary"` parse an empty or whitespace-only body as `{}`. This lists environments on `/env_state` and searches all runs on `/experiments/search`. Comparison still requires `env_ids`. Malformed JSON and non-object bodies return 400. Missing authentication returns 401.

Full searches default to 100 results. A limit of zero returns only the count. A null limit or a value above 1000 applies the 1000-row cap. Compact searches default to 20 results and reject limits outside 1–50. Both enforce the 10,000-row search window after applying the limit.

On the first tool call, check the existing `GET /health` at the configured base URL for the `X-Visdom-Read-Version: 1` response header. This route checks the server build before opening a workspace. A healthy response without the header asks the user to upgrade. A 404 at this stage asks them to check the base URL. Cache only a successful check. Each successful compact reply repeats the version header. A workspace-scoped reply also carries the resolved `X-Visdom-Workspace` slug. The reader verifies both before using the reply. Preserve 401 and 403 as access errors. A missing workspace or run at this stage is a data-access error.

The first compact read of a dormant workspace must leave its environment files untouched. Normal workspace initialization can create a directory and save `main`. After resolving the caller, bind compact reads to `loaded_space()` when present, or read from `workspace_storage()` on the storage worker. A fresh workspace lists zero environments. A disk-only read must leave the next ordinary writer free to initialize the workspace normally.

Use 20 rows by default, up to 50, for lists of runs, environments, windows and traces. Use 100 points by default, up to 500, for histories and plot points. Paged responses carry `total` and `next_offset`, which is null on the last page. Keep the existing search depth limit. Summaries exclude raw media, pane documents and full metric arrays. If an individual result is too large even on its own, return an explicit size error. The [implementation plan](mcp-read-compare-plan.md) defines the response budget and tests.

Each search page reads the current workspace. Adding or removing a matching run, or changing its sort value, can repeat or skip runs across pages. Pass the collected environment IDs to `compare_runs` to specify the comparison set.

## Load and release checks

Search still visits every saved environment in the chosen workspace. Compact output saves serialization and bandwidth. A named comparison only loads its selected runs. After updating live experiment metadata, the write handler queues its save on the single storage worker before yielding. A compact search, comparison or history request queued behind a successful save sees the updated metadata. Dashboard inspection also reads unsaved panes from memory.

A local run of `python example/benchmarks/read_requests.py` used 100 saved experiments with 1,000 observations each. Each figure below gives the full response followed by the compact response. CPU is median server time per request over three warmed batches. Peak memory is the highest resident size of a fresh server process for each measurement.

| Read | Simultaneous readers | Reply bytes | Server CPU (ms) | Peak memory (MiB) |
| --- | ---: | ---: | ---: | ---: |
| Top ten by latest loss | 1 | 739,890 → 1,324 | 45.10 → 41.59 | 87.9 → 86.5 |
| Top ten by latest loss | 4 | 739,890 → 1,324 | 45.41 → 42.58 | 88.2 → 86.5 |
| Compare two runs | 1 | 148,768 → 664 | 1.19 → 0.39 | 66.3 → 66.3 |
| Compare two runs | 4 | 148,768 → 664 | 1.07 → 0.27 | 66.5 → 66.4 |
| Read the first 100 loss samples | 1 | 74,621 → 5,206 | 0.72 → 0.56 | 66.3 → 66.3 |
| Read the first 100 loss samples | 4 | 74,621 → 5,206 | 0.60 → 0.47 | 66.3 → 66.3 |

The full response for a curve uses the existing one-run comparison, which sends all 1,000 samples. Search CPU still includes reading each saved experiment.

The first release covers a local connection and a workspace-key connection through the existing hosted gateway. One test uses the same environment ID with different values in two workspaces. Another reads a plot-only dashboard. A directly hosted MCP endpoint would serve clients that require a URL and would need its own per-user sign-in design.
