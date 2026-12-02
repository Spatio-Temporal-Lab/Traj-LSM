#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root/tikv"
unset STLSM_PREBUILT_ROCKSDB_DIR
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$root/build/cargo}"
cargo build --locked --release -p tikv-server --features 'portable sse openssl-vendored' "$@"
