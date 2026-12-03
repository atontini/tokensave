pub(crate) const RUST_GRAMMAR_ENV: &str = "TOKENSAVE_WASM_RUST_GRAMMAR";

// upstream tree-sitter-rust v0.24.2 release asset, matching Cargo.lock
pub(super) const RUST_GRAMMAR_SIZE: u64 = 1_118_099;
pub(super) const RUST_GRAMMAR_SHA256: &str =
    "24c89bd9252255e4aebbcbd7d2d308bd92c86dd95a130fdc80efa49577b8d738";

pub(crate) const CANCELLATION_POLL: std::time::Duration = std::time::Duration::from_millis(25);
