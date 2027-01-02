# Private Bitcoin continuous fork experiment

Design under review, based on Wolf fork 0d8272b. Only the isolated EQ21 workspace
and the Wolf auxiliary work library participate. Preserve the checked regtest
blocks 103 and 104 byte for byte. Keep existing Wcash and Zcash networks separate.

- A regtest validator reconstructs the 103 Bitcoin blocks. A separate experimental
  validator starts with a full digest check of the Bitcoin Core 965000 snapshot.
  Keep only requested outpoints in memory and account for the whole remainder
  as unavailable. Never accept a supplied value or an outpoint missing from the
  verified input. No signature may transfer between these experiments.
- Support independent one-input full-value sends, deposits and withdrawals.
  Require the original key for compressed P2PKH or native P2WPKH. Check coinbase
  maturity, positive output, fee, destination, proof, nullifiers and the aggregate
  value after each block. Use per-deposit trees in this experiment. This reveals
  which deposit was withdrawn and provides no anonymity guarantee.
- Continue after the withdrawal, including empty blocks. Verify the exact
  previous parent and child, independently check both proof targets, and
  recalculate each subsidy with the original Bitcoin boundary. Use 25-second
  timestamp steps. Maintain the private parent's one-coinbase V6 template profile.
  The separate parent node owns parent chain acceptance and difficulty.
- Test height 105, stale work, a repeated spend, altered recipients, an inactive
  outpoint, an immature reward and a one-satoshi reward surplus. Verify that a
  rejected candidate leaves the tip unchanged. Test persistence and peer replay.

These vectors require independent review before promotion. They do not select a
mainnet fork, change live consensus or authorize public mining.

## Reproduce the checks

Run from `eq21/`. Use the [private parent builds](mining.md#replay-the-saved-work)
and the [Bitcoin Core test binaries](history.md#reproduce-the-direct-spends).
The Python harness uses Python 3.11 or newer. The local tests below solve
Equihash jobs with a CPU in disposable test processes. Run them on a test
machine with sufficient memory. Keep the archive server free of solver work.

```sh
export RAYON_NUM_THREADS=4
cargo build --release --locked --bin eq21d
cargo test --workspace --release --locked -- --test-threads=1
export EQ21D="$PWD/target/release/eq21d"
export ZEBRAD="$STOCK"
export WOLF_TEMPLATE="$TEMPLATE"
python3 -IB tools/fork.py --bin "$EQ21D" --core "$CORE_BIN" --stock "$STOCK" --template "$TEMPLATE"
python3 -IB tools/test_continuous.py
```

The [January 2 run](continuous.txt) contains two separate trials.

1. Two wallets generated fresh proofs. Bitcoin Core agreed on the starting
   outpoints and rejected a child signature. The receiver withdrew 1,999,970,000
   atomic units. The measured interval between two publications was 25.011 s.
2. The [bridge test](../tools/test_continuous.py) used the public payment actions
   from blocks 103 and 104, obtained fresh Wolf templates and continued to 105.
   It submitted each complete parent to stock Zebra and the provider. A third
   parent node received each over P2P. All three returned the exact bytes.
   A late child synced to 105. Restart replay used a fresh set of parent nodes.

An additional [five-block test](../lab/src/bin/eq21d/fork/ledger_tests.rs)
spends a source output, shields that payment, withdraws, spends the withdrawal
and accepts an empty block. The parent histories in this test are synthetic.
The CPU solver supplies real work. These checks establish neither sustained
25-second production nor physical miner compatibility.

## Bitcoin checkpoint

The Rust [reader](../lab/src/snapshot.rs) accepts the pinned v2 file only.
It computes the [Core serialized digest](https://github.com/bitcoin/bitcoin/blob/v32.2/src/kernel/coinstats.cpp#L41-L88)
and checks the [height 965000 commitment](https://github.com/bitcoin/bitcoin/blob/v32.2/src/kernel/chainparams.cpp#L199-L202)
before exposing coins. Each selected output keeps its original txid, vout,
value, script, height and coinbase flag. There is no claim step. Unselected
outputs remain in the aggregate supply and cannot be spent in that session.
To validate another input, include it in the selection and replay. This is a
bounded experiment, unsuitable for a general peer that needs every outpoint.

Use an isolated directory containing a read-only `snapshot.dat`, an
`inputs.txt` of up to 4,096 unique public `txid:vout` lines, and any consecutive
child blocks beginning at `965001.json`. An empty selection checks the total.
Do not mix the regtest archive and a snapshot. No command accepts wallet keys.

```sh
printf '%s\n' '{"status":{}}' | "$EQ21D" fork-session "$SNAPSHOT_DIR"
```

A local coordinator can submit newline-delimited JSON over standard input.
The initial response and each successful append report the tip, untracked
reserve, tracked output count, supply, fees included in rewards and note count.
Use only trusted local paths. Every restart checks the full snapshot and replays
the saved blocks. Missing heights, conflicting input sources and failed appends
stop processing. Check failures leave the ledger unchanged.

```json
{"work":{"job":"job.json","action":{"empty":{}}}}
{"check":{"file":"solved.json"}}
{"append":{"file":"solved.json"}}
```

The [independent C++ reader](../tools/check_snapshot.cpp) verified a parallel
stream of 9,468,312,119 bytes on January 2. It reported 165,734,792 outputs,
114,686,949 transactions with unspent outputs and 2,007,789,800,887,204
satoshis. The file on disk, the Rust reader and Core import each require their
own verification. An aggregate does not prove anyone can sign a payment.

```sh
g++ -std=c++17 -O3 -Wall -Wextra -Werror tools/check_snapshot.cpp -lcrypto -o /tmp/eq21-check
/tmp/eq21-check "$SNAPSHOT_DIR/snapshot.dat"
```

## Private bridge

The [coordinator](../tools/continuous.py) binds only to loopback. By default
it starts at Bitcoin regtest height 102. It asks Wolf for each template and
passes the derived job to an external miner. To use the separate checkpoint
experiment, prepare the files above under `$STATE/chain/` and add
`--snapshot-lab`. That path retains a single verified child process. It has no
public Testnet parent support. The full checkpoint path needs a scale trial.

```sh
python3 -IB tools/continuous.py --bin "$EQ21D" --stock "$STOCK" --template "$TEMPLATE" --state "$STATE" --port 3333
```

Use `--actions DIR` to read a public action object from `HEIGHT.json` at the
next height. Missing files produce empty blocks. The [action definitions](../lab/src/bin/eq21d/fork/ledger.rs)
and [signature helper](../lab/src/direct.rs) encode a full-value single-input
payment with a 10,000-unit fee. Each withdrawal consumes a single deposit.
Only use disposable test keys. Fixed public miner scripts have no economic use.

Both parent and child targets must pass in this private trial. The parent
height advances once per child. The template requires one V6 coinbase and a
positive exponent-32 compact target. Child-only winners, public parent upgrades,
difficulty adjustment, reorganizations, full Bitcoin script semantics, wallet
recovery and a shared shielded commitment tree remain open. When a submission
has an uncertain outcome, preserve `pending.json` and reconcile both tips and
block bytes before any manual recovery. Never retry an ambiguous submission.
