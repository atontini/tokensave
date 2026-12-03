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
succeeds. The native process still provides isolation for Tree-sitter's
host C parser and the language-specific Rust traversal.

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
