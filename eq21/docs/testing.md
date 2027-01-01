# Running the EQ21 regtest node

Use macOS or Linux with Rustup, a C compiler and Python 3. The EQ21 workspace pins Rust 1.93.1 and a single Cargo.lock. Run the commands below from `eq21/`. The first command downloads dependencies. Subsequent test runs are offline.

```sh
cargo fetch --locked
./tools/verify.sh --epoch --live
```

## What runs

- The [history fork test](history.md) starts with original Bitcoin regtest blocks and spends inherited outputs directly. Use its separate harness for fresh merged mining and independent Bitcoin Core verification.

- The separate [full-node test](mining.md#local-full-node-test) pairs two EQ21 nodes with three Zcash daemons. The [recorded results](merged.txt) include a second validation of the saved blocks on fresh state. The commands below use synthetic parents unless explicitly stated.

- The default `./tools/verify.sh` replays the [published blocks](../lab/fixtures/blocks), generates new Ironwood proofs, mines locally and launches a producer and a replica with separate temporary directories. It uses the [stored Bitcoin snapshot](../lab/fixtures/snapshot.json). Keys are disposable. The Bitcoin key is public.
- The [sync test](../tools/sync.py) verifies the first block, stops the server, resumes at the next block, restarts the replica, disconnects both blocks and resynchronizes. It checks that corrupt work and an altered timestamp are rejected on disk. The optional `--paced` flag delays publication in this test.
- The [epoch test](../tools/epoch.py) runs with `--epoch`. It mines a total of 24 blocks on the payment branch, checks their timestamps and integer payouts, syncs a second data directory and replays it offline. An independently mined block with no claim creates a conflicting branch. The client rejects that sync and keeps its original block.
- The [live test](../tools/live.py) runs with `--live`. Both processes run at once. The producer waits for a replica, prepares the proofs, solves each job and schedules publication at 25 and 50 seconds. The test times the appearance of verified files on the replica using a monotonic clock. It requires the first to arrive before the second is published. Disk writes, verification and OS scheduling affect the measured interval. This is a local relay measurement with fixed difficulty.
- The optional `--source-check` validates the local Wolf mining sources against pinned files and compares them with the private parent sources. Run `python3 -IB tools/prepare_wolf.py` once beforehand. The [bootstrap](../tools/prepare_wolf.py) checks archive digests, extracts regular files into `.local` and refuses changes to cached files. Use Python 3.12 or a Python with the tarfile data filter backport.

## Claim on A and withdraw on B

Run `./tools/verify.sh --handoff` for the [two-process exercise](../tools/handoff.py)
with newly generated proofs and work. Add `--fresh-core` to use a regenerated
Bitcoin regtest snapshot. Add `--epoch` for a separate 24-block sync run.
The default target directory is `.local/iron-build`. The script respects
`CARGO_TARGET_DIR` if set.

The `claim` command binds only to loopback and waits ten seconds for `redeem`.
B creates a one-use wallet and sends a raw 43-byte public receiver with the
protocol tag and genesis identity. The peer connection is unauthenticated and
suitable only for disposable local fixtures. A sends the first solved block.
B validates and stores it before deriving the witness and authorizing the spend.
It returns the second solved block and checks A's acknowledgement of its tip.
The spending key expires with the B process. Restart checks cover the public
ledger only. The final transparent script and both miners' payout scripts use
public test destinations.

The fixed test clock advances by 25 seconds per block. A waits until 25 seconds
after learning B's receiver. B waits until 25 seconds after receiving A's block.
The harness checks a 24.9 to 27 second publication interval and fails on a late
job. This exercises timing on one host. It does not measure long-run difficulty
or demonstrate acceptance by a Zcash parent node.

The [captured public blocks](../lab/fixtures/handoff) can be verified against
the [run log](handoff.txt) with `cargo test --release --locked --bin eq21d replay_two_node_handoff -- --nocapture`.
The replay verifies consensus checks in the experiment. To observe independent
processes and timing, repeat the live exercise. For a new copy of both blocks,
pass `--save-public NEW_DIRECTORY` to `tools/handoff.py` with the binary path.

## Run the peers by hand

After building with the verification script, choose two new empty directories. In terminal A run the following and leave the process running. It prints a loopback address.

```sh
.local/iron-build/release/eq21d live .local/node-a
```

Use the printed port in terminal B. The two processes exit after transferring the second block. Each reports the resulting tip and aggregate balances in atomic units.

```sh
.local/iron-build/release/eq21d sync .local/node-b 127.0.0.1:PORT 2
.local/iron-build/release/eq21d status .local/node-b
```

To continue, use `eq21d mine .local/node-a 24` with the same binary path. Run `eq21d serve .local/node-a`, then repeat the sync command with the new port and final height 24. The server listens only on loopback. Stop it with Ctrl+C. Keep each test directory separate from all wallet or production data.

## Fresh Bitcoin Core capture

The optional `--fresh-core` flag starts Bitcoin Core with wallet and P2P disabled and a temporary loopback RPC port. It regenerates the [snapshot](../lab/fixtures/snapshot.json) and [audit record](../lab/fixtures/audit.json), compares both byte for byte, then uses the fresh snapshot in the Rust run.

For fresh captures, obtain the [Bitcoin Core 32.1 distribution](https://bitcoincore.org/bin/bitcoin-core-32.1/) for the host and follow [Core's release verification procedure](https://bitcoincore.org/en/download/). The local macOS arm64 archive matched a checksum list with verified signatures from two builders. Use the [matching converter](https://github.com/bitcoin/bitcoin/blob/v32.1/contrib/utxo-tools/utxo_to_sqlite.py). The extractor requires its exact SHA-256 digest. Point the runner at the verified binaries and converter if they are outside the defaults.

```sh
CORE_BIN=/path/to/bitcoin-32.1/bin \
CORE_CONVERTER=/path/to/utxo_to_sqlite.py \
./tools/verify.sh --fresh-core
```

## Evidence by layer

See the [recorded results](verification.txt) and the [state transition](../lab/src/bin/eq21d/chain.rs).

| Layer | What the test checks | Remaining work for a full node |
|---|---|---|
| [Bitcoin source](../tools/regtest.py) | Compare Core’s dump, script bytes, values, coinbase status, UTXO statistics and ancestry. After H+100, compare a historical capture byte for byte. | Two independent mainnet reconstructions, script policy, fees for tiny outputs, reorganization policy before genesis. |
| [Claim](../lab/src/lib.rs) | Match a pinned two-leaf registry, ordered by displayed transaction ID and output index. Verify a [BIP 322 Simple](https://bips.dev/322/) signature for P2WPKH over the test domain, exact leaf, fee, expiry and shielded effects. Reject a substituted outpoint or payment. | Scalable canonical manifest, network-specific transaction parsing, charge limits, consensus branch and authorization digest, hardware wallet support. |
| [Shielding](../ironwood/src/lib.rs) | The upstream [Orchard library](https://docs.rs/orchard/0.17.0/orchard/) builds Ironwood V3 bundles, proves each, authenticates signatures, decrypts the received note and uses a real Merkle witness to spend it. The exit signature covers the transparent P2PKH script, amount and fee. | Full transaction serialization and signature rules, a persistent note tree, other users, wallet recovery, shielded-to-shielded transfer and spending the resulting transparent output. |
| [Mining](../miner/src/lib.rs) | Build an isolated V6 parent fixture with a candidate commitment. Solve Equihash (200,9) and verify with the actual Wolf header library. [Stored fixtures](../lab/tests/wolf.rs) exercise both target classifications. | Production reward policies, child difficulty adjustment, multi-transaction validation, public peer sync, pool RPCs, ASIC integration and live rewards. |
| [Combined test](../lab/tests/payment.rs) | Precompute related bundles, admit the deposit before the exit, verify proof of work on each block, track spent outputs and all action nullifiers, then replay from empty state. Reject receipt reuse across two equally valued outpoints. | Automatic fork choice, mempool, delayed coinbase spending and a database that supports arbitrary numbers of transactions. |
| [Supply](../model/src/lib.rs) | Sum every remaining child subsidy for example H = 999,999, test all halving edges, rounding, final zero rewards and reserve bounds. | Consensus integration, independently verified UTXO total and fee handling through every real transaction path. |

The two test blocks use a local format. The parent coinbase, branch history, child block serialization and signing domains are specific to this experiment. The transparent output is recorded as an amount and a locking script. Neither Bitcoin nor Zcash receives the payment. The [node](../lab/src/bin/eq21d/main.rs) persists validated blocks as individual files, rebuilds state on startup and uses explicit disconnects. The [public bundle decoder](../ironwood/src/wire.rs) accepts exactly two actions per bundle. The prototype knows one two-output registry, one deposit tree and a limit of 24 blocks. It cannot import arbitrary mainnet UTXOs or spend the transparent payout.

## Focused rerun

```sh
CARGO_TARGET_DIR="$PWD/.local/iron-build" RAYON_NUM_THREADS=4 \
cargo test --release --offline --locked --manifest-path lab/Cargo.toml \
    --test payment -- --nocapture
```

The solver limits attempts and checks its time budget between attempts. A budget failure is a failed run. The tests never bypass proof checks to achieve a pass.
