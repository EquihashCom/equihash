# Bitcoin history and the EQ21 fork boundary

This isolated regtest design supersedes the claim experiment. It uses two phases on one chain. The design vector is Bitcoin regtest through height 102, then EQ21 heights 103 and 104. No production fork point has been chosen.

- Keep the original Bitcoin blocks and transaction IDs. Start at the actual regtest genesis. Bitcoin Core validates the branch independently. The EQ21 node reconstructs spendable outputs by executing the restricted fixture from the beginning. Exclude the genesis coinbase and provably unspendable scripts. Reject a missing block, an invalid witness or an unexpected final hash.
- Spend the height-1 reward on Bitcoin at 102. Split it into outputs of 30 and 19.9999 coins. Preserve the immature height-102 coinbase and its spending restrictions. In the first EQ21 block, sign one ordinary transparent payment and one Ironwood deposit against those two distinct outpoints. A signature binds the fork, amount, prevout, script, fee and payment. Reject a repeated input, a changed destination, an immature reward and a Bitcoin signature.
- The first new block names the exact last Bitcoin hash. Number the next block consecutively. Keep the 25-second child clock, split the remaining subsidy in 24 slots and validate the existing merged work with a separate Zcash parent height. The receiver withdraws the note in the second block. Check every amount in atomic units and account for fees exactly once.
- Store both eras, index the public outputs and retain spent records for inspection. A trace through transparent inputs stops at shielding. No public link from a private note to its eventual recipient is asserted.

These rules are for test vectors and technical review. They leave Wcash production networks, live Bitcoin, inherited Wolf consensus and existing test fixtures unchanged.

## Reproduce the direct spends

Run from `eq21/`. The Rust replay needs the locked Rust dependencies and the [Bitcoin prefix](../lab/fixtures/bitcoin-history.hex) and [EQ21 blocks](../lab/fixtures/fork) already checked into this tree.

```sh
cargo build --release --locked --bin eq21d
cargo test --release --locked --bin eq21d fork:: -- --test-threads=1 --nocapture
dir=$(mktemp -d)
target/release/eq21d fork-init "$dir" lab/fixtures/bitcoin-history.hex
cp lab/fixtures/fork/103.json lab/fixtures/fork/104.json "$dir/"
target/release/eq21d fork-status "$dir"
target/release/eq21d fork-trace "$dir" c076ee1481f936278d3753bc19de83123456e5b3fe54a33174197e81dbde6f72:1
```

The last query returns the original script, amount, Bitcoin block hash, height and input references. Follow the `inputs` outpoint to the height-1 coinbase. The `spent_by` record identifies the height-103 shield. To inspect the other payment, replace the final `:1` with `:0`. All amounts are integers in units of 0.00000001 EQ21. The low-volume test is publicly linkable by timing and amount. It makes no claim of anonymity.

For the independent checks set `CORE_BIN` to a verified Bitcoin Core 32.1 binary directory and `STOCK` and `TEMPLATE` as in the [Zebra build instructions](mining.md#replay-the-saved-work). These tests launch only disposable daemons on loopback. The Bitcoin test key is a public test vector. Never use it with real funds.

```sh
export RAYON_NUM_THREADS=4
python3 -IB tools/bitcoin_history.py --bin-dir "$CORE_BIN"
python3 -IB tools/test_archive.py --bin-dir "$CORE_BIN"
python3 -IB tools/fork.py --core "$CORE_BIN" --bin target/release/eq21d --stock "$STOCK" --replay lab/fixtures/fork
python3 -IB tools/fork.py --core "$CORE_BIN" --bin target/release/eq21d --stock "$STOCK" --template "$TEMPLATE"
```

The [test harness](../tools/fork.py) checks the following results in the [run log](history.txt).

| Chain height | Expected state |
|---|---|
| Bitcoin 0–101 | Regtest genesis and original blocks. Height 1 creates 50 BTC. Heights 2–101 pay unspendable outputs. |
| Bitcoin 102 | Bitcoin Core spends the height-1 output into two ordinary P2WPKH outputs. With the immature coinbase, three unspent outputs total 100 BTC. |
| EQ21 103 | The first new block extends the exact Bitcoin hash. Two disjoint signatures spend 30 and 19.9999 in inherited outputs. The recipient gets 29.9999 publicly and a separate wallet receives 19.9998 in Ironwood. Each payment pays 0.0001. |
| EQ21 104 | The second node recovers the note and withdraws 19.9997 after another 0.0001 fee. The original immature reward remains unspent. The two mining rewards include 4.16666666 of fresh subsidy and 0.0003 of fees. |

The first node sends the entire Bitcoin archive to an empty second node. The receiver verifies the prefix before supplying its public Ironwood address. Both peers exchange and verify the EQ21 blocks. A late third peer downloads both eras with `fork-sync` and reopens its files. Each EQ21 block includes the complete independently accepted Zcash block. Parent heights 1 and 2 are local to the private Zcash test network. They do not renumber the Bitcoin history.

The [Core fixture tool](../tools/bitcoin_history.py) regenerates the blocks with a fixed clock and submits them to a second clean Bitcoin Core node with assumevalid disabled. It compares original bytes and the live UTXOs. The signature control serializes the transparent EQ21 payment as a Bitcoin transaction. Bitcoin Core rejects the EQ21 signature, then accepts a Bitcoin signature for the same non-witness transaction in `testmempoolaccept`. No payment is broadcast. The [Rust tests](../lab/src/direct.rs) also check rejection in the other direction.

## Archive and production boundary

See [host preparation](host.md) for offline staging, disk checks, branch tests and independent UTXO comparisons.

[archive.py](../tools/archive.py) builds a separate SQLite lookup index from a fully synchronized, unpruned local Bitcoin Core node. It records raw blocks, transaction occurrences, output scripts, inputs and current unspent outpoints. It accepts explicit chain, height and block hash parameters. Resume a partial import with the same target. A changed anchor or disconnected prefix stops the import. The [archive test](../tools/test_archive.py) covers regtest including the local CLI, interruption and resume. Mainnet scale and historical duplicate transaction IDs still need testing. This index never supplies trusted balances to consensus.

The archive command takes an explicit node and target. For an already validated local Core node, choose a new database and use the same arguments for each batch. The example below indexes the first 100 blocks on an isolated regtest matching the saved prefix. Omit the limit to reach the target in one run.

```sh
python3 -IB tools/archive.py --bitcoin-cli "$CORE_BIN/bitcoin-cli" --datadir "$REGTEST_DIR" --rpcport "$REGTEST_PORT" --chain regtest --height 102 --anchor 27fe528ee6aa17b7206ad5ce73585f7cbcdbe4659b423d90db2657e10cdbf1e6 --db "$ARCHIVE_DB" --limit 100
```

The [Rust history verifier](../lab/src/history.rs) deliberately accepts one exact regtest boundary and a narrow set of Bitcoin transactions. The [post-fork ledger](../lab/src/bin/eq21d/fork/ledger.rs) supports [continuous private blocks](continuous.md), compressed P2PKH and P2WPKH authorization, a custom EQ21 signature domain, P2PKH payouts and a fixed test clock. It replays the stored files on startup. It has no production wallet, general script interpreter or ongoing fork choice.

For a full Wolf network profile, validate Bitcoin history under Bitcoin rules through a reviewed activation height and hash. Preserve outpoint IDs, values, scripts, creation heights, coinbase flags and median-time context. Route post-fork headers, difficulty, transactions and peer messages by era. Implement reorganization undo, checkpoint validation, mempool conflicts, wallet indexing and replay protection across all supported Bitcoin scripts. A complete reindex must reproduce the same unspent outputs and pool totals. Never create a second balance for an inherited output.
