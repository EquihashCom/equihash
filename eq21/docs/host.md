# Preparing a Bitcoin history host for EQ21

This procedure prepares a Bitcoin Core archive and tests EQ21 against an isolated Bitcoin fork. It leaves the fork height undecided. The [EQ21 prototype](history.md) still accepts only the regtest history through height 102 and two new EQ21 blocks. A Bitcoin history database never authorizes a spend.

## Before first use

Run from `eq21/` as an unprivileged account. Use existing directories on the intended data volumes for `CORE_VOLUME` and `ARCHIVE_VOLUME`. Use Python 3.11+, SQLite, Rust 1.93.1, a C/C++ toolchain and verified Bitcoin Core 32.1 release files. Keep node data, RPC cookies, dumps and build artifacts outside the Git checkout. The [local results](host.txt) cover macOS arm64. Linux hardware and mainnet history require separate qualification.

```sh
python3 -IB tools/preflight.py --core-dir "$CORE_VOLUME" --archive-dir "$ARCHIVE_VOLUME"
```

[Preflight](../tools/preflight.py) reports CPU, memory, architecture, tool versions and free space. Supply `--bin-dir` only with trusted Bitcoin executables. Optional `--min-core-gib` and `--min-archive-gib` thresholds fail the check if the available space is insufficient. Requirements are summed for the same device. Separate partitions may share an underlying pool or quota. Check actual storage allocation on the host.

Budget separately for Core, raw block copies, transaction and script indexes, the independent dump, its SQLite conversion and SQLite temporary files. Measure database growth during a limited first import before extrapolating. A fixed nominal drive size does not establish capacity.

## Stage the reader offline

Set `TARBALL` to the host's [Core release](https://bitcoincore.org/bin/bitcoin-core-32.1/) after checking the release signatures. Use a new, private path for `READER` and an available loopback `PORT`. [Staging](../tools/stage_core.py) checks the SHA-256 against pinned hashes for Linux x86-64, Linux ARM64 or macOS ARM64, matches the host architecture, extracts only bitcoind and bitcoin-cli and records a local receipt. Existing paths are refused.

```sh
python3 -IB tools/stage_core.py --root "$READER" --tarball "$TARBALL" --chain main --rpcport "$PORT"
python3 -IB tools/preflight.py --core-dir "$READER/data" --archive-dir "$ARCHIVE_VOLUME" --bin-dir "$READER/bin"
```

The command writes files only. It starts no service. The reader has no wallet, incoming P2P listener, REST API or public RPC. Peer networking starts disabled. Full block storage, script verification with assumevalid disabled and the coin statistics index are enabled. The cookie user can call only the listed inspection methods. Keep the cookie private and bound to this installation. Do not replace the configuration of an existing node.

## Rehearse before connecting

Build the separate EQ21 workspace. When using the prepared source bundle, run inside `source/eq21` with the bundled Cargo source replacement and the indicated Rust toolchain installed. A standalone checkout needs `cargo fetch --locked` before the offline build.

```sh
cargo build --release --locked --offline --bin eq21d
tools/qualify_host.sh "$TARBALL" "$READER/bin" "$CONVERTER" target/release/eq21d
```

Use the matching [Core 32.1 converter](https://github.com/bitcoin/bitcoin/blob/v32.1/contrib/utxo-tools/utxo_to_sqlite.py) for `CONVERTER`. The tool checks its pinned SHA-256 before running it. The [rehearsal](../tools/qualify_host.sh) uses fresh temporary directories, loopback RPC and offline chains. It exercises a restricted main configuration at genesis only and refuses to import an unsynced chain. Run the separate [merged mining test](history.md#reproduce-the-direct-spends) with the two Zebra builds.

The [branch test](../tools/test_branch.py) advances Bitcoin using a separate Bitcoin signature after the fork. A higher-work Bitcoin branch reverses that spend. A second branch replaces the original fork point while retaining the same payment. Both original EQ21 spends must remain unchanged. A fresh EQ21 import of the replacement prefix must fail. The test covers Bitcoin-side reorganization behavior. EQ21 post-fork automatic branch selection is still pending.

## Import after Bitcoin validation

Outbound sync is an explicit deployment step. Start only the dedicated reader with `"$READER/bin/bitcoind" -datadir="$READER/data" -nosettings -networkactive=1` when the host is ready for public Bitcoin peers. Monitor the validated tip using `"$READER/bin/bitcoin-cli" -datadir="$READER/data" getblockchaininfo`. No service installation, outbound sync or production activation is part of the rehearsal.

After Core is fully synchronized, set an explicit analysis height `H` and independently checked block hash `HASH`. This pair labels one archive, without changing EQ21 consensus. Set `DB` to a new database path and `RESERVE_GIB` to the free space budget. Start with a limited batch.

```sh
python3 -IB tools/archive.py --local-http --datadir "$READER/data" --chain main --rpcport "$PORT" \
  --height "$H" --anchor "$HASH" --db "$DB" --progress --min-free-gib "$RESERVE_GIB" --limit 1000
```

[The importer](../tools/archive.py) reuses a local HTTP connection. It checks network, validation state, anchor and archived tip. Each batch of at most 100 blocks commits together. Progress on stderr reports only completed batches and the current database size. The reserve is checked between blocks and before committing, so allow headroom for a block and the journal. After interruption or a low-space stop, rerun with the same target. Omit the limit to finish. A conflicting branch requires a separate database. Preserve earlier evidence.

## Independently compare the inherited outputs

Obtain a v2 UTXO dump from a separately validated Core node at the exact same hash and height. The dedicated reader cannot write dumps through its restricted RPC. Use the verified converter's default hex mode on a new database. Keep row order unchanged and close both databases cleanly. An index on `utxos(txid,vout)` avoids a large temporary sort.

```sh
python3 -IB tools/reconcile.py --archive "$DB" --core-db "$CONVERTED" --dump "$DUMP" \
  --converter "$CONVERTER" --height "$H" --tip "$HASH"
```

[Reconciliation](../tools/reconcile.py) checks every converted record against the original dump and then compares ordered unspent outputs by outpoint, integer value, script, creation height and coinbase flag. It emits totals, an EQ21 audit digest and counts and amounts by locking script, including coinbase outputs still immature at the next height. A script classification alone does not establish spend support. The current test wallet exercises only native P2WPKH inputs.

The audit digest differs from Core's MuHash. It identifies the exact compared records, without authenticating the choice of fork or proving the absence of bugs shared between inputs. Preserve the target, software revisions and reports with the archive. Investigate any mismatch before using the results.
