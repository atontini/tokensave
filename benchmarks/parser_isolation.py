#!/usr/bin/env python3
"""Measure extraction backends on the same committed corpus (Linux)."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time

from cpu_profiles import MCP, process_tree

SAMPLE_SECONDS = 0.01
COMMAND_TIMEOUT_SECONDS = 300
WATCH_POLL_SECONDS = 0.025
WATCH_TIMEOUT_SECONDS = 20


def measure(binary, arguments, env, cwd):
    finished = threading.Event()
    usage = {}
    with tempfile.TemporaryFile() as log:
        start = time.monotonic()
        child = subprocess.Popen(
            [binary, *arguments], cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=log,
            start_new_session=True,
        )

        def reap():
            _, status, resources = os.wait4(child.pid, 0)
            child.returncode = os.waitstatus_to_exitcode(status)
            usage.update(wall_seconds=time.monotonic() - start,
                         cpu_seconds=resources.ru_utime + resources.ru_stime)
            finished.set()

        waiter = threading.Thread(target=reap)
        waiter.start()
        peak_rss = 0
        try:
            while not finished.is_set():
                _, rss = process_tree(child.pid)
                peak_rss = max(peak_rss, rss)
                if time.monotonic() - start > COMMAND_TIMEOUT_SECONDS:
                    raise TimeoutError(arguments)
                finished.wait(SAMPLE_SECONDS)
        finally:
            if not finished.is_set():
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            waiter.join()

        log.seek(0)
        if child.returncode:
            raise RuntimeError(log.read().decode(errors="replace"))
        grammar_ready_us = []
        if "TOKENSAVE_WASM_RUST_GRAMMAR" in env:
            for line in log:
                if b"WASM" in line and (b"native parser" in line or b"native worker" in line):
                    raise RuntimeError(line.decode(errors="replace"))
                if b'"operation":"wasm_rust_parser_ready"' in line:
                    grammar_ready_us.append(json.loads(line)["fields"]["elapsed_us"])

    return usage | {"sampled_peak_tree_rss_bytes": peak_rss,
                    "grammar_ready_us": grammar_ready_us}


def graph_signature(project):
    ignored = {
        "nodes": {"updated_at"},
        "edges": {"id"},
        "files": {"indexed_at", "modified_at"},
        "unresolved_refs": {"id"},
    }
    signatures = {}
    uri = (project / ".tokensave" / "tokensave.db").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as database:
        for table, excluded in ignored.items():
            columns = [row[1] for row in database.execute(f"PRAGMA table_info({table})")
                       if row[1] not in excluded]
            quoted = ['"' + column.replace('"', '""') + '"' for column in columns]
            selected = ", ".join(quoted)
            query = f"SELECT {selected} FROM {table} ORDER BY {selected}"
            digest = hashlib.sha256()
            count = 0
            for row in database.execute(query):
                digest.update(json.dumps(row).encode() + b"\n")
                count += 1
            signatures[table] = {"rows": count, "sha256": digest.hexdigest()}
    if not signatures["files"]["rows"]:
        raise RuntimeError("benchmark corpus produced an empty index")
    return signatures


def daemon_samples(binary, project, env, watched_file, content, first_edit, repeats):
    config = Path(env["HOME"]) / ".tokensave" / "config.toml"
    with config.open("a") as stream:
        stream.write('filesystem_watch_enabled = true\nwatcher_debounce = "50ms"\n')
    start = time.monotonic()
    daemon = MCP(binary, project, env)
    startup = time.monotonic() - start
    samples = []
    peak_rss = 0
    uri = (project / ".tokensave" / "tokensave.db").as_uri() + "?mode=ro"
    try:
        # Watch registration follows startup catch-up on a background task.
        time.sleep(1)
        with sqlite3.connect(uri, uri=True) as db:
            for iteration in range(repeats):
                path = watched_file.as_posix()
                original, = db.execute("SELECT content_hash FROM files WHERE path = ?",
                                       (path,)).fetchone()
                start = time.monotonic()
                # Replace the previous edit with a distinct source length.
                data = content + b"\n" * (first_edit + iteration)
                (project / watched_file).write_bytes(data)
                while True:
                    updated, = db.execute("SELECT content_hash FROM files WHERE path = ?",
                                          (path,)).fetchone()
                    if updated != original:
                        break
                    if time.monotonic() - start > WATCH_TIMEOUT_SECONDS:
                        raise TimeoutError(f"daemon did not index watched edit to {path}")
                    _, rss = process_tree(daemon.process.pid)
                    peak_rss = max(peak_rss, rss)
                    time.sleep(WATCH_POLL_SECONDS)
                samples.append({"edit_to_index_seconds": time.monotonic() - start,
                                "query_ms": daemon.probe()})
            if "TOKENSAVE_WASM_RUST_GRAMMAR" in env:
                log = os.pread(daemon.log.fileno(), daemon.log.seek(0, 2), 0)
                if b"using the native parser" in log or b"retrying with a native worker" in log:
                    raise RuntimeError("WASM daemon fell back to native extraction")
    finally:
        daemon.close()
    if daemon.process.returncode:
        raise RuntimeError(f"daemon shutdown failed: {daemon.process.returncode}")
    return {"startup_seconds": startup, "samples": samples,
            "sampled_peak_tree_rss_bytes": peak_rss, "graph": graph_signature(project)}



def archive(repository, revision, destination):
    with tempfile.TemporaryFile() as stream:
        subprocess.run(["git", "-C", repository, "archive", revision],
                       stdout=stream, check=True)
        stream.seek(0)
        with tarfile.open(fileobj=stream) as sources:
            members = (entry for entry in sources if entry.isfile() or entry.isdir())
            sources.extractall(destination, members=members, filter="data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--wasm-binary", type=Path)
    parser.add_argument("--wasm-grammar", type=Path)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--rev", required=True)
    parser.add_argument("--change", action="append", type=Path, required=True,
                        help="Relative path of a source file to change; repeat for batch sync")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--sync-repeats", type=int, default=20)
    parser.add_argument("--daemon-repeats", type=int, default=0,
                        help="Measure watcher-driven edits and queries against one daemon")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.wasm_binary) != bool(args.wasm_grammar):
        parser.error("--wasm-binary and --wasm-grammar must be supplied together")
    if platform.system() != "Linux":
        parser.error("process-tree RSS sampling requires Linux /proc")
    if args.daemon_repeats < 0:
        parser.error("daemon repeat count must be nonnegative")
    if min(args.workers, args.repeats, args.sync_repeats) < 1:
        parser.error("worker and repeat counts must be positive")
    if len(set(args.change)) != len(args.change):
        parser.error("changed files must be distinct")
    if any(path.is_absolute() or ".." in path.parts for path in args.change):
        parser.error("changed files must be inside the corpus")
    available = sorted(os.sched_getaffinity(0))
    if args.workers > len(available):
        parser.error("worker count exceeds available CPUs")
    os.sched_setaffinity(0, available[:args.workers])
    binary = args.binary.resolve(strict=True)
    binaries = {"subprocess": binary, "in_process": binary}
    if args.wasm_binary:
        binaries["wasm"] = args.wasm_binary.resolve(strict=True)
    if any(path.name != "tokensave" for path in binaries.values()):
        parser.error("each executable must be named tokensave for worker mode")
    grammar = args.wasm_grammar.resolve(strict=True) if args.wasm_grammar else None
    revision = subprocess.check_output(
        ["git", "-C", args.repo, "rev-parse", args.rev + "^{commit}"], text=True
    ).strip()
    artifacts = {}
    for mode, path in binaries.items():
        with path.open("rb") as stream:
            artifacts[mode] = {
                "bytes": path.stat().st_size,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            }
    if grammar:
        with grammar.open("rb") as stream:
            artifacts["grammar"] = {
                "bytes": grammar.stat().st_size,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            }
    results = {
        "corpus_commit": revision, "changed_files": list(map(str, args.change)),
        "host": platform.platform(), "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "trial_count": args.repeats, "sync_samples_per_trial": args.sync_repeats,
        "load_average_at_start": os.getloadavg(), "worker_limit": args.workers,
        "artifacts": artifacts,
        "rss_sample_interval_seconds": SAMPLE_SECONDS, "runs": [],
    }
    with tempfile.TemporaryDirectory(prefix="tokensave-parser-bench-") as directory:
        root = Path(directory)
        corpus = root / "corpus"
        corpus.mkdir()
        archive(args.repo, revision, corpus)
        files = [(path, (corpus / path).read_bytes()) for path in args.change]
        for trial in range(args.repeats):
            modes = list(binaries)
            offset = trial % len(modes)
            for mode in modes[offset:] + modes[:offset]:
                binary = binaries[mode]
                with tempfile.TemporaryDirectory(dir=root) as run_directory:
                    run = Path(run_directory)
                    project = run / "project"
                    shutil.copytree(corpus, project)
                    env = {
                        "PATH": os.environ["PATH"], "HOME": str(run / "home"),
                        "TOKENSAVE_UPDATE_CHECK": "false",
                        "TOKENSAVE_SKIP_AGENT_MAINTENANCE": "1",
                        "TOKENSAVE_WORKERS": str(args.workers),
                    }
                    config = Path(env["HOME"]) / ".tokensave"
                    config.mkdir(parents=True)
                    (config / "config.toml").write_text("upload_enabled = false\n")
                    if mode == "in_process":
                        env["TOKENSAVE_DISABLE_SUBPROCESS"] = "1"
                    elif mode == "wasm":
                        env["TOKENSAVE_WASM_RUST_GRAMMAR"] = str(grammar)
                    full = measure(binary, ["init", "--no-git-hook",
                                            "--cpu-usage", "performance", str(project)], env, project)
                    full["graph"] = graph_signature(project)
                    row = {"mode": mode, "trial": trial, "full": full}
                    for operation, changed in (("single", files[:1]), ("batch", files)):
                        samples = []
                        start = args.sync_repeats if operation == "batch" else 0
                        for iteration in range(start, start + args.sync_repeats):
                            for path, content in changed:
                                (project / path).write_bytes(content + b"\n" * (iteration + 1))
                            samples.append(measure(binary, ["sync", str(project)], env, project))
                        row[operation] = samples
                        row[operation + "_graph"] = graph_signature(project)
                    if mode == "wasm":
                        probe = measure(binary, ["sync", "--force", str(project)],
                                        env | {"TOKENSAVE_LOG": "debug", "TOKENSAVE_WORKERS": "1"}, project)
                        if not probe["grammar_ready_us"]:
                            raise RuntimeError("no WASM Rust grammar was loaded in the diagnostic run")
                        row["diagnostic_grammar_ready_us"] = probe["grammar_ready_us"]
                    if args.daemon_repeats:
                        path, content = files[0]
                        row["daemon"] = daemon_samples(
                            binary, project, env, path, content,
                            2 * args.sync_repeats + 1, args.daemon_repeats,
                        )
                    results["runs"].append(row)
                    args.output.write_text(json.dumps(results, indent=2) + "\n")
            rows = [row for row in results["runs"] if row["trial"] == trial]
            for row in rows[1:]:
                baseline = rows[0]
                if (row["full"]["graph"], row["single_graph"], row["batch_graph"]) != (
                    baseline["full"]["graph"], baseline["single_graph"], baseline["batch_graph"]
                ):
                    raise RuntimeError(f"graph mismatch in trial {trial}: {baseline['mode']} vs {row['mode']}")
                if args.daemon_repeats and row["daemon"]["graph"] != baseline["daemon"]["graph"]:
                    raise RuntimeError(f"daemon graph mismatch in trial {trial}: {row['mode']}")


if __name__ == "__main__":
    main()
