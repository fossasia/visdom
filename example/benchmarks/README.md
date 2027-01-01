<!-- Copyright 2017-present, The Visdom Authors
     All rights reserved.

     This source code is licensed under the license found in the
     LICENSE file in the root directory of this source tree. -->

# Benchmarks

Scripts here answer **"how fast is it, and does that change with the size of
the data already plotted?"** They are not tests: pytest does not collect them
(`testpaths` is `py/tests`) and nothing in CI runs them.

They exist because performance claims about visdom have historically been made
from scripts that were never checked in, so nobody could reproduce or extend
them. A number produced here can be re-run on any two commits.

| Script | Question |
|---|---|
| `update_append.py` | What does the server spend appending one point to a plot? |
| `payload_build.py` | What does the Python client spend building one payload? |
| `encode.py` | What do `NanSafeEncoder` and `stringify` cost over `json.dumps`? |
| `experiment_scan.py` | What does a search over every environment on disk cost? |
| `server_memory.py` | How does server RSS change as traces, visited dashboards, or polling queues grow? |
| `env_snapshot.py` | What does the copy an environment save starts from cost? |
| `media_encode.py` | What does sending an image cost, and what does the PNG level trade? |

```bash
python example/benchmarks/update_append.py
python example/benchmarks/update_append.py --breakdown
python example/benchmarks/payload_build.py
python example/benchmarks/encode.py
python example/benchmarks/experiment_scan.py
python example/benchmarks/env_snapshot.py
python example/benchmarks/media_encode.py
```

Each accepts `--sizes` (comma-separated workload sizes), `--repeat` (timed
calls per size) and `--warmup` (untimed calls first). `--breakdown` re-runs the
append with the operations on the update path wrapped in timers, for a tenth
of `--repeat`. `experiment_scan.py` also takes `--envs`, how many environments
to put on disk, and `env_snapshot.py` takes `--panes`, how many windows to put
in the environment it copies. `media_encode.py` reads `--sizes` as image edges
in pixels, so its workload grows with the square of them.

`experiment_scan.py` and `env_snapshot.py` compare two implementations in one
process, timing them alternately. Running one side per process would measure
the machine's drift between the two runs as much as the code, which is the trap
that makes import- and scan-time comparisons look like wins.

`env_snapshot.py` inlines its baseline, because dev's snapshot is a single
`copy.deepcopy` call. `experiment_scan.py` cannot: its baseline is a whole
class, so it reads dev's `json_store.py` out of git with `git show` and imports
it as a second live module. That needs an `upstream` remote, since the baseline
is `git merge-base upstream/dev HEAD`.

## How they measure

**In-process, by default.** The client's `_handle_post` and the server's
Tornado request are stubbed out, so what is timed is visdom's own Python work.
A number measured across a socket is dominated by the socket; the costs these
scripts track are CPU costs that grow with the plot, and they stay invisible
end-to-end until they are already large. `_harness.py` holds the timing loop
(`time.perf_counter`, p50 and p95 over sorted per-call samples) and the
fixtures, and it puts this checkout's `py/` ahead of any installed `visdom` so
that comparing two commits compares the two commits.

The server benchmarks drive their wrap functions through the suite's own
`FakeHandler` (`py/tests/testutils/fakes.py`), which already carries every
attribute a handler reads off the application. `StubHandler` subclasses it to
replace the three methods that record into lists with counters, because a
benchmark runs the handler tens of thousands of times and keeping every
broadcast would put the garbage collector inside the measurement.

`update_append.py --server` is the exception: it drives a server that is
already running, over HTTP, for the end-to-end figure.

```bash
python -m visdom.server -port 8097            # in one shell
python example/benchmarks/update_append.py --server --port 8097
```

The pane a server append grows is the server's, not this process's, so
`--server` resets it by re-plotting the whole trace before each timed call --
the same job `truncate_traces` does in process, and likewise untimed. That
costs a full create per iteration, so give `--server` a smaller `--repeat`
(50 is plenty) when running the larger sizes.

## Reading the output

Output is a markdown table, so it can be pasted straight into a PR body.

**The shape matters more than the absolute numbers.** Appending one point is
O(1) work, so a `p50 ms` column that climbs with `points` means a training run
costs time quadratic in its own length — which is what issues
[#1805](https://github.com/fossasia/visdom/issues/1805) and
[#695](https://github.com/fossasia/visdom/issues/695) describe from opposite
ends. Absolute milliseconds move with the machine; the growth does not.

`--breakdown` splits one append across the operations it reaches, and the
`calls` column is the part that carries the finding:

```
breakdown at 4000 points -- mean cost of one append
| operation        | calls | ms    | share |
|------------------|-------|-------|-------|
| stringify        | 2     | 6.072 | 84%   |
| deepcopy         | 1     | 0.621 | 9%    |
| make_patch       | 1     | 0.453 | 6%    |
| broadcast encode | 1     | 0.033 | 0%    |
| unattributed     | -     | 0.057 | 1%    |
| one append       | 1     | 7.235 | 100%  |
```

The timers sit on the attributes `UpdateHandler.wrap_func` resolves, rather
than calling each operation directly on a pane of the right size, so a commit
that takes a call off the update path reports `0` calls and no time instead of
the cost the operation would have had. `unattributed` is the handler's own
work plus the timing overhead, which is a pair of `perf_counter` calls per
operation — enough that the instrumented `one append` sits a little above the
`p50` in the summary table, so read the shares rather than the milliseconds.

For the same reason, the regression tests in `py/tests/` assert *shape* —
which functions an append calls, and that the work at 4,000 points matches the
work at 500 — never wall-clock time. CI runners are shared and noisy, and a
`assert elapsed < x` on a two-version matrix fails at random.

Small-payload client numbers are a floor, not a cost: a one-point append costs
the client far less than the wire it is about to cross. Client CPU matters for
large arrays, for media encodes, and under `AsyncVisdom`, where it is
GIL-serialised across the bridge's threads.

`media_encode.py` is where that last case is visible: the PNG encode is the
whole cost of an image, it is charged per pixel, and the level it runs at is
the one lever over it. Noise would make that table unreadable -- an
incompressible image takes the same time and the same bytes at every level --
so the fixture is a smooth, correlated-channel picture, like a photograph or a
rendered plot.

## Live server memory

On macOS or Linux, run the three independent workloads with:

```sh
python example/benchmarks/server_memory.py
```

Each workload starts a fresh loopback-only server from the checkout on an
OS-assigned port with temporary storage. The benchmark uses the HTTP and
polling endpoints directly, so it needs no browser or downloaded frontend
assets.

- `trace` appends batches to one live line without viewers. Check
  `retained_points` alongside RSS as you vary `--updates` or `--batch-size`.
  Use `--max-points N` to retain and check the newest N points. Add
  `--archive-history` to save the full run on disk and report `archived_points`.
  After the last RSS sample the benchmark reads the archive in pages of up
  to 10,000 points, checking every coordinate and trace name in order.
  Both options affect only `trace` when running all three workloads.
- `dashboards` seeds saved environments, restarts the server, then visits each
  dashboard and drains its messages before moving on. Vary `--dashboards` and
  `--points-per-trace`. Try `--env-idle-seconds 10 --settle-seconds 25` to measure
  the existing idle eviction setting against the default, which disables it.
- `polling` replaces points in a fixed-size trace while one viewer stops
  polling. It measures RSS before draining and verifies the backlog afterward.
  Compare the default with a 1 MiB per-viewer queue using the same inputs.

  ```sh
  python example/benchmarks/server_memory.py polling --updates 400
  python example/benchmarks/server_memory.py polling --updates 400 --max-poll-queue-bytes 1048576
  ```

  The limit applies only to this workload. Set it high enough for the initial
  dashboard. The benchmark checks the final trace even if the viewer has
  disconnected. It reports `queue_limit_exceeded: true` and zero remaining
  messages only when the server logged an overflow and the session is closed.
  A stale viewer, failed handshake or incomplete backlog fails the run.
  Keep the stall below the 15-second idle timeout when comparing runs.

To compare the same 25,000-point run with unlimited retention, a rolling
window, and a rolling window with full history on disk, run

```sh
python example/benchmarks/server_memory.py trace
python example/benchmarks/server_memory.py trace --max-points 1000
python example/benchmarks/server_memory.py trace --max-points 1000 --archive-history
```

Pass one workload name as the positional argument to run it alone. JSON output
includes settings, RSS before and after the requests, RSS after the optional
settle period, the highest observed RSS, and p50/p95 HTTP latency in
milliseconds. Dashboard latency covers the environment-load request. Polling
drains and final verification reads are excluded from latency. The final reads
for the trace and polling workloads happen after the last RSS sample.

RSS measures the server process, including its allocator and runtime.
`sampled_peak_rss_kib` can miss spikes between samples. Use the same workload
settings and sample interval when comparing commits, and repeat runs before
drawing conclusions from small changes.
