//! Experimental Rust grammar loading inside the extraction worker.
mod constants;

use std::cell::RefCell;
use std::fs::File;
use std::io::Read;
use std::path::Path;
use std::path::PathBuf;
use std::sync::OnceLock;
use std::time::Instant;

use sha2::Digest;
use sha2::Sha256;
use tree_sitter::wasmtime;
use tree_sitter::Parser;
use tree_sitter::Tree;
use tree_sitter::WasmStore;

use constants::RUST_GRAMMAR_SHA256;
use constants::RUST_GRAMMAR_SIZE;

pub(crate) use constants::CANCELLATION_POLL;
pub(crate) use constants::RUST_GRAMMAR_ENV;

// Only the authenticated worker entry point can activate WASM extraction.
static RUST_GRAMMAR: OnceLock<PathBuf> = OnceLock::new();

thread_local! {
    static RUST_PARSER: RefCell<Option<Parser>> = RefCell::new(load_rust_parser());
}

pub(crate) fn enable_in_worker() {
    if let Some(path) = std::env::var_os(RUST_GRAMMAR_ENV) {
        let _ = RUST_GRAMMAR.set(PathBuf::from(path));
    }
}

pub(super) fn parse_rust(source: &str) -> Option<Tree> {
    RUST_GRAMMAR.get()?;
    RUST_PARSER.with_borrow_mut(|cached| {
        let tree = cached.as_mut()?.parse(source, None);
        if tree.is_none() {
            // Discard the failed store. The native parser handles this file
            // and subsequent requests in the same watchdog-bounded worker.
            *cached = None;
            eprintln!("[tokensave] WASM Rust parser failed; using the native parser");
        }
        tree
    })
}

fn load_rust_parser() -> Option<Parser> {
    let path = RUST_GRAMMAR.get()?;
    let start = Instant::now();
    match open_rust_parser(path) {
        Ok(parser) => {
            crate::debug_log::event(
                crate::debug_log::Level::Debug,
                "index",
                "wasm_rust_parser_ready",
                || serde_json::json!({ "elapsed_us": start.elapsed().as_micros() }),
            );
            Some(parser)
        }
        Err(error) => {
            eprintln!(
                "[tokensave] WASM Rust parser unavailable ({error}); using the native parser"
            );
            None
        }
    }
}

fn open_rust_parser(path: &Path) -> Result<Parser, Box<dyn std::error::Error>> {
    if !path.is_absolute() {
        return Err("grammar path must be absolute".into());
    }
    let file = File::open(path)?;
    if !file.metadata()?.is_file() {
        return Err("grammar path must identify a regular file".into());
    }
    let mut bytes = Vec::new();
    file.take(RUST_GRAMMAR_SIZE + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 != RUST_GRAMMAR_SIZE
        || hex::encode(Sha256::digest(&bytes)) != RUST_GRAMMAR_SHA256
    {
        return Err("unexpected Rust grammar size or SHA-256 digest".into());
    }

    let engine = wasmtime::Engine::default();
    let mut store = WasmStore::new(&engine)?;
    let language = store.load_language("rust", &bytes)?;
    let mut parser = Parser::new();
    parser.set_wasm_store(store)?;
    parser.set_language(&language)?;
    Ok(parser)
}
