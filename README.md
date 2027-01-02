# Equihash (EQ21)

An experimental Bitcoin history fork with 25-second EQ21 blocks, Equihash
merged mining and optional Ironwood shielding. The local node replays Bitcoin
regtest from genesis and spends inherited outputs directly.

**Isolated tests only.** No mainnet, sale, airdrop, public RPC or redemption for BTC. The Bitcoin test key is public. Never enter a seed or send funds. The inherited Wcash and Zcash binaries still target their original networks. Use the disposable configurations in the test scripts.

## Continuous private mining

The [continuous trial](eq21/docs/continuous.md) extends the fork past the first
withdrawal. It adds a private Wolf jobs loop and a separate bounded reader for
Bitcoin Core's height 965,000 snapshot. [Test evidence](eq21/docs/continuous.txt)
includes three consecutive paired blocks on local nodes. Public Testnet mining
and general Bitcoin script support remain open.

## Verify the Bitcoin fork

The [history test](eq21/docs/history.md) keeps original Bitcoin blocks 0–102.
EQ21 block 103 extends the Bitcoin tip and spends two inherited outpoints.
One pays transparently and the other shields to a second node. That node
withdraws the note in block 104. A third peer synchronizes both eras.
No claim, membership proof or snapshot is required in this path.

```sh
cd eq21
cargo test --release --locked --bin eq21d fork:: -- --test-threads=1 --nocapture
```

[Bitcoin blocks](eq21/lab/fixtures/bitcoin-history.hex) · [EQ21 blocks](eq21/lab/fixtures/fork) · [Run log](eq21/docs/history.txt) · [Trace an output](eq21/docs/history.md#reproduce-the-direct-spends)

The test covers one regtest fork point, P2WPKH inputs and two new blocks.
The inherited Wolf daemon still needs an EQ21 network profile. The older
snapshot and claim tests below remain for regression coverage.

## Prepare a Bitcoin history host

[Run the offline server rehearsal](eq21/docs/host.md) to check storage, stage
a walletless Core reader and test interrupted indexing. The [reconciliation
tool](eq21/tools/reconcile.py) compares individual outputs against a separate
Bitcoin Core dump. [Local results](eq21/docs/host.txt) include Bitcoin
reorganizations on both sides of the fork.

## Earlier merged mining test with local Zcash nodes

Two `eq21d` processes mined a claim and an Ironwood withdrawal. A stock Zebra
full node accepted the complete Zcash block embedded in each EQ21 block on a
private NU8 network. A second stock node received both through peer relay.
The [public blocks](eq21/lab/fixtures/merged) include the exact Equihash
solutions. Both implementations rejected altered solutions below both targets.

[Reproduce the run](eq21/docs/mining.md#local-full-node-test) · [Recorded results](eq21/docs/merged.txt)

## Legacy claim exercise

From the repository root, run the [two-node exercise](eq21/tools/handoff.py).

```sh
cd eq21
cargo build --release --locked --bin eq21d
RAYON_NUM_THREADS=4 python3 -IB tools/handoff.py --bin target/release/eq21d
```

Node B generates a disposable Ironwood spending key and gives A its public address.
A claims a 50 BTC regtest output and mines the deposit. B verifies the block,
decrypts the 49.9999 EQ21 note, spends it and mines a 49.9998 EQ21 transparent
payment. A independently checks the withdrawal. Both nodes restart and replay
their own files. B then rolls back the withdrawal and requests it from A again.

To replay the [saved pair](eq21/lab/fixtures/handoff) from the [recorded run](eq21/docs/handoff.txt),
use `cargo test --release --locked --bin eq21d replay_two_node_handoff -- --nocapture` inside `eq21/`.

## Verify the saved blocks

From a clone with Rustup, a C compiler and Python 3 on macOS or Linux, run the following commands. The first build downloads locked Rust dependencies.

```sh
cd eq21
cargo test --locked --release --bin eq21d replay_public_payment -- --nocapture
```

The [first block](eq21/lab/fixtures/blocks/1.json) contains the signed P2WPKH claim and shielded deposit. The [second](eq21/lab/fixtures/blocks/2.json) spends the note. The test revalidates both from [Bitcoin Core’s regtest snapshot](eq21/lab/fixtures/snapshot.json) using only public data.

| After block | Unclaimed EQ21 | In Ironwood | Transparent payout | Miner rewards including fees |
|---|---:|---:|---:|---:|
| 0 | 100 | 0 | 0 | 0 |
| 1 | 50 | 49.99990000 | 0 | 2.08343333 |
| 2 | 50 | 0 | 49.99980000 | 4.16686666 |
| 24 | 50 | 0 | 49.99980000 | 50.00020000 |

The two fees transfer 0.0002 EQ21 to the miner. Block 24 completes one Bitcoin subsidy interval of 50 coins in this early test era. The proposed supply limit is 21 million EQ21, including inherited outputs. The [schedule](eq21/docs/supply.md) follows the remaining Bitcoin subsidy after the chosen snapshot height. No mainnet height has been selected.

## Mine and synchronize

Run these from `eq21/`. The full local suite generates new proofs and uses disposable data directories.

```sh
cargo fetch --locked
./tools/verify.sh --epoch --live
```

The 25-second interval follows [Zcash’s target spacing](https://zips.z.cash/zip-0218). The default test uses a fixed clock, optional timed publication and synthetic parent jobs. The separate merged test submits two real blocks to local Zebra processes. EQ21 still lacks difficulty adjustment and a public pool. The legacy claim exercise supports one deposit, one withdrawal and up to 24 blocks. It can disconnect blocks explicitly and rejects a conflicting peer history. Automatic fork choice and wallet recovery remain open.

[Run log](eq21/docs/verification.txt) · [Commands and test coverage](eq21/docs/testing.md) · [Engineering plan](eq21/README.md) · [Mining](eq21/docs/mining.md) · [Claim rules](eq21/docs/claims.md)

## Source

This repository is a fork of [w-cash/wolf](https://github.com/w-cash/wolf/tree/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f), derived from [Zebra](https://github.com/ZcashFoundation/zebra). The EQ21 code and its own Cargo workspace live in [eq21/](eq21). The [original Wolf README](README-WOLF.md) documents the inherited software only.
