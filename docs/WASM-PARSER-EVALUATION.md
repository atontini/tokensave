# WASM parser isolation evaluation

Tracking issue [#1288](https://github.com/aovestdipaperino/tokensave/issues/1288).

The stable baseline is v7.18.0, commit
`a42f8997c511fb7ea6783292a4b8baf05d049bcc`. Build from a clean checkout
using the release profile, locked dependencies and the tag's pinned Rust
1.100.0 toolchain. Use the same feature set on both builds.

## Extraction pipeline

`extract_files_isolated` selects a worker count from the CPU and memory
profiles, available memory and `TOKENSAVE_WORKERS`. The native path creates a
pool of fresh subprocesses for each nonempty batch. A child constructs its
language registry, reads and decodes each source from disk, runs the
extractor, sanitizes its output, and sends the result and file metadata back.
The length-prefixed bincode protocol sends paths to the worker and graph
facts back to the parent. Source bytes are read by the child. The pool
dispatches independent files in parallel and the watchdog kills workers on
timeout or cancellation. The parent still owns graph resolution and writes
the database. Worker startup and IPC are candidate costs. The native
in-process reference removes both and estimates their combined cost on the same corpus. It provides weaker crash isolation.

At the stable tag, Tree-sitter 0.26.9 offers a Wasmtime-based grammar store
behind its optional WASM feature. Grammar code runs in the guest and the
Tree-sitter C parser, tree traversal, language-specific extraction and
database writes run on the host. The store caps its grammar linear memory
at 128 MiB. The public Rust API constructs the store internally and exposes
no per-store fuel or epoch deadline controls. A progress callback alone
cannot bound time spent in a guest scanner call. Before running it in the
daemon process, demonstrate an enforceable guest execution budget, verify
that cancellation interrupts an active call, and audit the host's native
boundary. Keeping a process watchdog for an initial WASM probe would retain
subprocess startup and IPC in its measured workload.

## Evaluation criteria

Set before measuring WASM. Compare each workload with the native subprocess
backend on paired builds on the same machine and corpus. Require exact
graph equivalence for indexed files, nodes, edges and unresolved references,
and verify fallback and cancellation with an intact or recoverable index.

- Require at least 10% improvement in median full indexing time or median
  sampled aggregate peak RSS in at least two corpus sizes on one platform.
- Limit regressions in median full indexing time, p95 single-file sync and
  p95 batch sync to 5% on each supported corpus and platform. Use at least
  20 samples per sync workload per trial and report the run-to-run spread.
- Report cold startup, warm daemon latency, total CPU, peak RSS, raw and
  compressed executable sizes, module compile/instantiate time,
  communication costs and supported grammar coverage. Sampled RSS can miss
  brief peaks and counts shared resident pages per process.
- Report unsupported configurations and failed or inconclusive runs.
  Complete the Windows, Linux and macOS matrix and review isolation and
  dependency impact before merging.

## Linux baseline collection

Run the harness with a trusted, locally cloned multilingual Git corpus at a
specific revision. Use the same selected source files and CPU affinity for
every backend. The harness stages a tracked snapshot of regular files,
uses explicit project paths and fresh temporary user configuration, and
alternates backend order. Each trial starts with an empty database. Host
filesystem caches remain under OS control. Incremental sync measurements
launch a fresh CLI process against the indexed project. These measurements
do not represent repeated daemon requests.

```sh
cargo build --release --locked --no-default-features --features lite
python3 -B benchmarks/parser_isolation.py \
  --binary /path/to/stable/target/release/tokensave \
  --repo /path/to/corpus --rev COMMIT \
  --change src/example.rs --change tools/example.py \
  --workers 2 --repeats 5 --sync-repeats 20 --output baseline.json
```

The raw JSON includes affinity, corpus commit, executable digest and size,
and per-run wall time, process CPU time, sampled process-tree RSS, and graph
hashes. Changes append blank lines so the two modes receive identical source
edits across trials. Use the same command with different pinned corpora for
each size class.

## Prototype and Linux correctness checks

The opt-in build uses Tree-sitter 0.26.9 and Wasmtime 36.0.23. It loads the
published Rust v0.24.2 grammar by matching its size and SHA-256 digest.
Workers read at most the expected asset size plus one byte. Each worker
constructs one parser and store on its first Rust request and reuses them
for subsequent Rust files in that batch. The current pool and headroom
policy bound the number of stores. Worker exit releases the store and
compiled module. Compilation happens separately in each worker.

The native worker watchdog bounds startup, parsing and host traversal
under the per-file timeout. Experimental workers poll for cancellation
while the parent waits for a response. Startup validation errors and
reported parse errors use the native Rust grammar in the same worker.
Timeouts and worker exits can trigger one retry in a fresh native worker.
The parent consumes a complete result only after the IPC operation
succeeds. The worker process contains crashes in the host C parser and
Rust traversal. It runs with the caller's filesystem permissions.

The public [tree-sitter-rust v0.24.2](https://github.com/tree-sitter/tree-sitter-rust/tree/v0.24.2)
corpus at `77a3747266f4d621d0757825e6b11edcbf991ca5` produced matching
graph hashes across the three modes in a Linux correctness smoke test.
The comparison covered 32 indexed files, 848 nodes, 247 edges and 1,724
unresolved references. It covered a full index, Rust-only and mixed
incremental sync, and repeated watcher edits and queries in one daemon.
The smoke test used a development WASM build and a release stable build.
Use matched release builds for performance comparisons.

Seven focused extract-worker tests passed, including bad module validation
and a blocked module read on a FIFO followed by native retry. A separate
Linux SIGTERM probe interrupted a worker blocked on that FIFO in about
0.11 seconds, reaped the worker and preserved the prior graph. The next
native sync indexed the pending edit. This exercises the watchdog path
using a blocked read. A real guest trap and Windows/macOS shutdown still
need platform tests.

To include the WASM mode in the Linux harness, build the candidate with
`--no-default-features --features lite,wasm-parser-experiment`. Download the
published [tree-sitter-rust.wasm](https://github.com/tree-sitter/tree-sitter-rust/releases/download/v0.24.2/tree-sitter-rust.wasm)
release asset. Add `--wasm-binary /path/to/candidate/target/release/tokensave`
and `--wasm-grammar /path/to/tree-sitter-rust.wasm` to the baseline command.
Use a Rust path as the first `--change` argument to exercise the WASM parser
in single-file sync and watcher edits. Add `--daemon-repeats 20` to collect
watcher update and query samples. The watcher timings include debounce and
the readiness polling interval.

## Verification and availability

The [native discovery samples](../benchmarks/parser-isolation/linux-native-discovery.json)
and [Linux correctness smoke samples](../benchmarks/parser-isolation/linux-correctness-smoke.json)
record the commands' graph checks and raw timings. The host was an Intel
Core i5-8350U on Linux 7.0.0-44 with Rust 1.100.0. The workloads were pinned
to CPUs 0 and 1. Discovery shared the host with compilation and desktop
activity. The benchmark makes no claim about a performance difference from
the discovery or correctness runs.

Clippy, the focused worker tests, the Python benchmark test suite and the
wiki checks completed on Linux. The refreshed RustSec audit gave the same
findings on both lockfiles. It rejected the existing yanked
`pin-project-lite 0.2.17` and reported the two existing allowed unmaintained
dependencies, `bincode` and `proc-macro-error2`.

Windows and macOS execution, a large-corpus comparison, and a guest trap
fault-injection test remain open. The prototype retains worker startup and
graph serialization, so its measurements are evidence about Wasmtime
overhead inside a worker. A comparison that removes worker IPC needs a
separately bounded in-process design.

## Paired Linux release results

Both executables used `cargo build --release --locked --no-default-features
--features lite` on Rust 1.100.0. The WASM build added
`wasm-parser-experiment` at commit `2c7030984289565597de6381df19d82045d54134`.
The harness rotated backend order over five trials. Per mode it ran five
fresh full indexes, 100 single-file syncs, 100 batch syncs and 25 watched
daemon edits. The table uses the median of full runs and the nearest-rank
p95 across each group's sync samples.

### Rust grammar repository

Use `--change bindings/rust/lib.rs --change grammar.js --change src/scanner.c`
and `--daemon-repeats 5` with the corpus revision above.
The [paired raw results](../benchmarks/parser-isolation/linux-paired-release.json)
include every sample, artifact digests and complete graph signatures.

| Mode | Full index median (range), ms | Files/s | Full CPU, ms | Peak tree RSS, MiB | Single sync p95, ms | Batch sync p95, ms | Existing-index daemon open, ms | Watcher edit p95, ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Native subprocess | 98.8 (97.4–99.2) | 323.9 | 121.7 | 58.8 | 125.5 | 101.5 | 17.0 | 108.6 |
| Native in-process | 99.2 (98.2–187.0) | 322.5 | 105.7 | 33.1 | 132.1 | 101.9 | 17.0 | 106.7 |
| WASM in subprocess | 181.4 (179.1–183.3) | 176.4 | 255.0 | 84.1 | 221.2 | 217.1 | 33.7 | 162.2 |

Graph signatures matched in every paired trial. Separately instrumented
single-worker runs took 54.7–77.0 ms to read, verify, compile and load the
grammar and create the parser. The existing IPC still carries the
extraction result in each WASM run. The harness measures total wall time
and the combined module setup time. It does not isolate native IPC
serialization or individual Wasmtime setup stages.

The native binary was 145,092,968 bytes. The WASM build added 8,883,056
bytes to the executable and used a separate 1,118,099-byte grammar asset.
The WASM worker exceeded the 5% latency regression budget on this corpus
and also increased peak RSS. The current prototype does not qualify for
promotion under the declared criteria.

### Tree-sitter core repository

Use [tree-sitter v0.26.9](https://github.com/tree-sitter/tree-sitter/tree/v0.26.9)
at `7f534862c3ec939c3a6ee147f7600ef5c1bf900f` with
`--change crates/cli/src/main.rs --change lib/src/parser.c
--change lib/lldb_pretty_printers/ts_tree.py --daemon-repeats 5`.
The [paired raw results](../benchmarks/parser-isolation/linux-core-paired-release.json)
cover 385 indexed files.

| Mode | Full index median (range), ms | Files/s | Full CPU, ms | Peak tree RSS, MiB | Single sync p95, ms | Batch sync p95, ms | Existing-index daemon open, ms | Watcher edit p95, ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Native subprocess | 1,477.9 (1,385.2–3,092.3) | 260.5 | 1,967.2 | 86.5 | 912.0 | 747.5 | 18.9 | 752.9 |
| Native in-process | 2,109.1 (1,789.7–2,356.7) | 182.5 | 2,307.6 | 76.6 | 745.2 | 1,232.7 | 19.9 | 646.2 |
| WASM in subprocess | 1,546.1 (1,545.0–1,789.4) | 249.0 | 2,182.3 | 105.5 | 1,154.8 | 906.9 | 20.4 | 669.8 |

Graph signatures matched in every paired trial. Separately instrumented
grammar setup took 55.4–80.2 ms. There was substantial run-to-run
variability, including a 3.09 s native full run. WASM exceeded the 5%
regression budget for single-file and batch sync p95 on this corpus.

On the same host, `gzip -n -c` produced 21,126,305 bytes for the native
executable and 24,276,575 bytes for the WASM-enabled executable. The
separately compressed grammar was 116,685 bytes.

Retain the native backend as the default. These two workloads evaluate the
worker-contained Rust prototype. They leave the IPC-eliminating design,
large repositories and the Windows and macOS matrix open.
