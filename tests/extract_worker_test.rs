//! Tests that the hidden `extract-worker` subcommand cannot be invoked
//! by users in a way that would let them turn the tokensave binary into
//! an arbitrary code-execution vector.

use std::io::Write;
use std::process::{Command, Stdio};

fn worker_bin() -> &'static str {
    env!("CARGO_BIN_EXE_tokensave")
}

#[test]
fn worker_without_token_env_var_exits_nonzero() {
    let mut child = Command::new(worker_bin())
        .arg("extract-worker")
        .env_remove("TOKENSAVE_WORKER_TOKEN")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn worker");
    drop(child.stdin.take());
    let status = child.wait().expect("wait");
    assert!(
        !status.success(),
        "worker must reject invocation without TOKENSAVE_WORKER_TOKEN env var"
    );
}

#[test]
fn worker_with_malformed_token_env_var_exits_nonzero() {
    let mut child = Command::new(worker_bin())
        .arg("extract-worker")
        .env("TOKENSAVE_WORKER_TOKEN", "not-hex-at-all")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn worker");
    drop(child.stdin.take());
    let status = child.wait().expect("wait");
    assert!(!status.success(), "malformed token must be rejected");
}

#[test]
fn worker_with_wrong_length_token_exits_nonzero() {
    // 16 hex chars = 8 bytes, but TOKEN_LEN is 32.
    let mut child = Command::new(worker_bin())
        .arg("extract-worker")
        .env("TOKENSAVE_WORKER_TOKEN", "deadbeefdeadbeef")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn worker");
    drop(child.stdin.take());
    let status = child.wait().expect("wait");
    assert!(!status.success(), "short token must be rejected");
}

#[test]
fn worker_with_correct_env_but_wrong_stdin_token_exits_nonzero() {
    // Set a valid-format env var, then send wrong bytes on stdin.
    // Worker should detect the mismatch and exit non-zero.
    let token_hex = "0".repeat(64); // 32 bytes of zeros, hex-encoded
    let mut child = Command::new(worker_bin())
        .arg("extract-worker")
        .env("TOKENSAVE_WORKER_TOKEN", &token_hex)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn worker");
    {
        let stdin = child.stdin.as_mut().expect("piped");
        // 32 bytes of 0xFF — definitely not the expected zeros.
        stdin.write_all(&[0xffu8; 32]).expect("write stdin");
    }
    drop(child.stdin.take());
    let status = child.wait().expect("wait");
    assert!(!status.success(), "wrong stdin token must be rejected");
}

#[test]
fn extract_worker_subcommand_is_hidden_from_help() {
    let output = Command::new(worker_bin())
        .arg("--help")
        .output()
        .expect("run --help");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    let combined = format!("{stdout}{stderr}");
    assert!(
        !combined.contains("extract-worker"),
        "extract-worker must be hidden from --help output, got:\n{combined}"
    );
}

#[cfg(feature = "wasm-parser-experiment")]
#[test]
fn invalid_wasm_grammar_falls_back_to_native_extraction() {
    let temporary = tempfile::tempdir().expect("create isolated test workspace");
    let grammar = temporary.path().join("invalid.wasm");
    std::fs::write(&grammar, b"not a wasm module").expect("write invalid grammar");

    check_wasm_fallback(temporary.path(), &grammar, "WASM Rust parser unavailable");
}

#[cfg(all(unix, feature = "wasm-parser-experiment"))]
#[test]
fn blocked_wasm_worker_is_replaced_with_native_worker() {
    let temporary = tempfile::tempdir().expect("create isolated test workspace");
    let grammar = temporary.path().join("blocked.wasm");
    let status = Command::new("mkfifo")
        .arg(&grammar)
        .status()
        .expect("create FIFO to stall the worker before loading the grammar");
    assert!(status.success());

    check_wasm_fallback(temporary.path(), &grammar, "retrying with a native worker");
}

#[cfg(feature = "wasm-parser-experiment")]
fn check_wasm_fallback(root: &std::path::Path, grammar: &std::path::Path, diagnostic: &str) {
    let home = root.join("home");
    let project = root.join("project");
    let config = home.join(".tokensave");
    std::fs::create_dir_all(&config).expect("create isolated configuration directory");
    std::fs::create_dir(&project).expect("create test project");
    std::fs::write(
        config.join("config.toml"),
        "upload_enabled = false\nextraction_timeout_secs = 1\n",
    )
    .expect("write watchdog timeout and disable reporting");
    std::fs::write(project.join("main.rs"), "fn main() {}\n").expect("write Rust fixture");

    let output = Command::new(worker_bin())
        .args(["init", "--no-git-hook", "--cpu-usage", "low"])
        .arg(&project)
        .env("HOME", &home)
        .env("USERPROFILE", &home)
        .env("TOKENSAVE_UPDATE_CHECK", "false")
        .env("TOKENSAVE_SKIP_AGENT_MAINTENANCE", "1")
        .env_remove("TOKENSAVE_DISABLE_SUBPROCESS")
        .env("TOKENSAVE_WASM_RUST_GRAMMAR", grammar)
        .output()
        .expect("index Rust fixture");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stderr}");
    assert!(stderr.contains(diagnostic), "{stderr}");

    let indexed = Command::new(worker_bin())
        .args(["tool", "search", "main"])
        .current_dir(&project)
        .env("HOME", &home)
        .env("USERPROFILE", &home)
        .env("TOKENSAVE_UPDATE_CHECK", "false")
        .env("TOKENSAVE_SKIP_AGENT_MAINTENANCE", "1")
        .output()
        .expect("search native fallback output");
    assert!(indexed.status.success());
    assert!(String::from_utf8_lossy(&indexed.stdout).contains("main.rs"));
}
