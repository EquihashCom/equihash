#!/bin/sh
# Re-run the network tests locally. Fetch the Cargo dependencies once first.
set -eu
cd "$(dirname "$0")/.."
core=false
paced=""
long=false
live=false
handoff=false
archive=false
for arg in "$@"; do
    case "$arg" in
        --fresh-core) core=true ;;
        --paced) paced="--paced" ;;
        --epoch) long=true ;;
        --live) live=true ;;
        --handoff) handoff=true ;;
        --source-check) archive=true ;;
        *) echo "usage: tools/verify.sh [--fresh-core] [--paced] [--epoch] [--live] [--handoff] [--source-check]" >&2; exit 2 ;;
    esac
done
mkdir -p .local
if "$archive"; then
    python3 -IB tools/prepare_wolf.py --offline
    python3 -IB tools/check_mining.py .. .local/wolf-parent
fi
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/.local/iron-build}"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-3}"
export RAYON_NUM_THREADS="${RAYON_NUM_THREADS:-4}"
unset EQ21_REGTEST_SNAPSHOT
if "$core"; then
    scratch=$(mktemp -d "$PWD/.local/capture.XXXXXXXX")
    trap 'rm -rf -- "$scratch"' EXIT
    trap 'exit 1' HUP INT TERM
    python3 -IB tools/regtest.py --bin-dir "${CORE_BIN:-.local/core/bitcoin-32.1/bin}" \
        --converter "${CORE_CONVERTER:-.local/core/utxo_to_sqlite.py}" --out "$scratch/core"
    cmp lab/fixtures/snapshot.json "$scratch/core/snapshot.json"
    cmp lab/fixtures/audit.json "$scratch/core/audit.json"
    export EQ21_REGTEST_SNAPSHOT="$scratch/core/snapshot.json"
    echo 'PASS fresh Bitcoin Core capture matches both pinned fixtures'
else
    echo 'Using stored Bitcoin Core fixture. Pass --fresh-core to regenerate.'
fi
cargo test --workspace --locked --offline --release -- --test-threads=1 --nocapture
cargo build --bin eq21d --locked --offline --release
# The optional switch is either empty or the single literal --paced.
python3 -IB tools/sync.py --bin "$CARGO_TARGET_DIR/release/eq21d" $paced
if "$long"; then
    python3 -IB tools/epoch.py --bin "$CARGO_TARGET_DIR/release/eq21d"
fi
if "$live"; then
    python3 -IB tools/live.py --bin "$CARGO_TARGET_DIR/release/eq21d"
fi
if "$handoff"; then
    python3 -IB tools/handoff.py --bin "$CARGO_TARGET_DIR/release/eq21d"
fi
