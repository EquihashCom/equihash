# Merge mining EQ21 with Zcash

**The local two-block test uses the private NU8 V6 coinbase path.** Zcash is the parent. EQ21 is the only child. Participating pools send one [Zcash Stratum](https://zips.z.cash/zip-0301) Equihash (200,9) job to miners. Each chain checks its own target and pays its own rewards. A child winner need never enter the Zcash chain. Only work that commits to EQ21 contributes security.

## Block timing

Zcash targets **25 seconds per block** under [ZIP 218](https://zips.z.cash/zip-0218), effective from [NU7 mainnet height 3,543,405](https://zips.z.cash/zip-0259). The [NU8 parent code](https://github.com/w-cash/wolf/blob/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3/zebra-chain/src/parameters/network_upgrade.rs#L263-L296) retains that target. EQ21 independently targets **25 seconds** from block 1. [Its supply model](../model/src/lib.rs) allocates each successive Bitcoin block subsidy over 24 child blocks. The two chains have separate difficulties and tips. Equal target spacing does not imply that they find blocks together.

The regtest caller advances a simulated clock. `mine_at(candidate, timestamp)` writes the parent time into header bytes 100–103 in little-endian order before solving. `verify_at` rebuilds the expected header using the caller's timestamp and checks both targets. A witness from one test time fails at the next, even if its timestamp is edited to match. The original `mine` and `verify` wrappers keep fixture time 1. The standard run advances the clock immediately. The optional paced and live tests delay publication to measure actual arrival intervals. These tests do not estimate network difficulty.

## Local full-node test

Two [public EQ21 blocks](../lab/fixtures/merged) contain complete Zcash blocks accepted by a stock Zebra validator. See the [captured run and replay](merged.txt). No public chain was contacted. Use disposable local processes only. The test harness launches its own loopback RPCs without cookie authentication and stops them on exit. Run it on a trusted single-user machine.

### Replay the saved work

From `eq21/`, build the child and run its offline regression. It checks the parent digest at both heights, the shield and withdrawal, then rejects altered work and a changed reward.

```sh
cargo build --release --locked --bin eq21d
cargo test --release --locked --bin eq21d replay_merged_payment_and_reject_changed_work
```

For independent Zcash validation, use [Zebra 8.0.1 at ffb7970](https://github.com/ZcashFoundation/zebra/tree/ffb797028f9559fe330ee87f40d23068174cd834). Fresh mining also needs the [Wolf template provider at 7ac35e4](https://github.com/w-cash/wolf/tree/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3). Build these in separate clean source trees with their own lockfiles. The recorded macOS run used Git archives of these commits, Clang, LLVM 21 and Rust 1.97.1 because the parent's pinned 1.100.0 compiler was unavailable locally. Use the pinned toolchain where available. In each parent source tree run

```sh
CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 cargo build --locked --bin zebrad -p zebrad --no-default-features
```

Set `STOCK` to the absolute path of the stock `target/debug/zebrad` and `TEMPLATE` to the separate Wolf build. In `eq21/` run

```sh
export RAYON_NUM_THREADS=4
python3 -IB tools/merged.py --bin target/release/eq21d --stock "$STOCK" --replay lab/fixtures/merged
python3 -IB tools/merged.py --bin target/release/eq21d --stock "$STOCK" --template "$TEMPLATE"
```

The first command needs only stock Zebra and the child. It starts at genesis and checks both heights in order. The second mines new solutions with fresh disposable wallet keys. Add `--save NEW_DIRECTORY` to the second command to retain public block JSON. Allow several minutes for local peer discovery, proof generation and two scheduled publication slots. The harness rejects intervals outside 24.9–27 seconds. Child timestamps advance by exactly 25 seconds from a fixture clock. Parent timestamps start at the first template time and advance by 25 seconds within the template's permitted range.

### What each process checks

1. The [harness](../tools/merged.py) starts an isolated custom Zcash Testnet with the standard testnet genesis, unique magic, NU8 active at height 1, no slow start or funding streams, an easy target limit and explicit `disable_pow = false`. Ordinary Zebra regtest skips PoW. No peer outside loopback is configured. The test injects genesis and requires full verification above genesis.
2. A Wolf template process connects to a stock peer for sync. It requests one transparent V6 coinbase with a reserved auxiliary suffix. The [miner](../miner/src/merged.rs) reconstructs the original roots, inserts a commitment to the EQ21 candidate, checks that the txid stayed fixed and the authorization commitment changed, then solves one header against both targets. The EQ21 target is fixed at `0x203fffff`.
3. A claims the Bitcoin regtest output and shields to B. B verifies A's block, recovers the note and mines the withdrawal using a fresh job on the accepted parent. A verifies B's block. Both EQ21 processes independently replay their files. The merged profile has its own genesis identity and refuses synthetic work.
4. In each EQ21 JSON file, hex-decode `work`. Bytes 0–7 are `EQ21ZEC1`, bytes 8–39 contain the history root, and the remaining 1,651 bytes are the exact serialized Zcash block. Its first 1,487 bytes are the header. Both validators reject a one-bit solution mutation chosen to keep the header hash below both targets. The original block must pass EQ21 replay and the isolated stock node's `submitblock`. The harness requires a null result, matching best hash and byte-identical `getblock(hash, 0)` output.
5. In a fresh run, the template node must also accept the original block. A separate stock peer receives it over P2P alone after genesis. All three Zebra nodes must return the same bytes. The independent submission validator has no peers.
6. A new EQ21 process downloads height 1 from a loopback peer and restarts before requesting height 2. It verifies that a child ID alone cannot resume a merged sync. After catching up it repeats the request, disconnects the withdrawal in its disposable directory and downloads it again. Both public files and the full ledger must match the source.

The merged commands `merged-serve DIR`, `merged-sync DIR 127.0.0.1:PORT HEIGHT` and `merged-rollback DIR HEIGHT` are local test tools. Resume requests and final payment acknowledgements bind the EQ21 ID to the corresponding Zcash parent hash. This matters when two parent solutions commit to the same child. Each parent is usable only with a successor that points to it. A mismatch ends the session without changing the peer's verified prefix. The ordinary synthetic profile keeps its original protocol.

The child verifies the parent link, exact coinbase layout, child commitment, roots, solution and thresholds. Zebra independently enforces contextual parent rules including history, difficulty and reward. The child alone cannot attest that Zebra accepted the block. This test covers only two successive dual winners with empty parent mempools. It does not implement public pool operation, child difficulty adjustment, independent fork choice, arbitrary parent transactions or a full EQ21 network in the inherited Wolf daemon.

## Evidence and limits on 1 January 2027

The source pins match the public [`w-cash/wolf`](https://github.com/w-cash/wolf) branch heads checked on this date. Track `main` for the child and coordinator, and `zec-parent-v8.0.1` for the separate Zcash template patch. The [bootstrap](../tools/prepare_wolf.py) checks fixed archive hashes. Review branch changes before moving either pin. EQ21 has no runtime dependence on another auxiliary chain.

| Component | Evidence | Remaining question |
|---|---|---|
| [Wolf child and coordinator at `ab94883`](https://github.com/w-cash/wolf/tree/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f) | [PR 80](https://github.com/w-cash/wolf/pull/80) reports 218 selected checks and solved synthetic NU8 vectors. | How should a full Wolf child handle competing valid parent witnesses for the same EQ21 candidate? |
| [Private parent at `7ac35e4`](https://github.com/w-cash/wolf/blob/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3/docs/wcash-nu8-parent-recovery.md) | [PR 79](https://github.com/w-cash/wolf/pull/79) reports 89 selected checks, including a transparent private proposal with empty mempool. | Does the exact template pass with ordinary V7 transactions, fees, lockboxes and shielded payouts? |
| [Zebra 8.0.1](https://github.com/ZcashFoundation/zebra/releases/tag/v8.0.1) | The private parent builds on this release. It stops after Zcash mainnet block 3,777,123, estimated 12 January 2027. | Rebase and qualify on a supported release before public operation. Preserve upstream end-of-support checks. |

## Reproduce the local checks

Run from `eq21/` with Python 3.12 or a version with the tarfile data filter. The first command fetches two source archives, checks their pinned SHA-256 hashes and skips links. For cached archives, append `--offline`. Existing regular files must match. The extracted trees serve as fixtures. Use separate reviewed full source checkouts for upstream builds.

```sh
python3 -IB tools/prepare_wolf.py
python3 -IB tools/check_mining.py .. .local/wolf-parent
export CARGO_TARGET_DIR="$PWD/.local/iron-build"
cargo test --release --locked --manifest-path miner/Cargo.toml
cargo test --release --locked --manifest-path lab/Cargo.toml --test wolf
cargo test --release --locked --manifest-path lab/Cargo.toml --test payment
```

Add `--offline` to each Cargo command after caching dependencies.

- [The Python check](../tools/check_mining.py) reads 25 pinned files, compares commitment and Merkle code, and reconstructs both coinbase digests for two fixed NU8 V6 fixtures. It runs no checkout code or PoW verification.
- [The Rust replay](../lab/tests/wolf.rs) checks two stored synthetic solutions against the child and parent targets. One qualifies for both chains, one for the child alone.
- [The lab miner](../miner/src/lib.rs) binds a supplied 32-byte candidate to a separate test domain in a V6 coinbase, builds a fresh header and calls the standard Equihash solver. Wolf verifies Equihash and the child target `0x203fffff`, then checks the parent target `0x207fffff` against the same hash. These deliberately easy targets require a dual winner for the demo. The solver limits attempts and checks its runtime budget between them. Tests reject changes to the candidate, payout, timestamp, header or solution.
- [The payment test](../lab/tests/payment.rs) commits the checked claim, prior tip, height and miner reward before solving. It checks work again before applying each staged ledger change.

The caller must validate the claim and commit the child reward before mining. The parent predecessor, history and one-zatoshi payout are synthetic. These checks establish local work and byte compatibility only. The separate full-node test above submits complete blocks to Zebra.

## Why carry the template patch

[NU8](https://zips.z.cash/zip-0280) permits a V6 coinbase alongside ordinary V7 transactions. Wolf's [private template builder](https://github.com/w-cash/wolf/blob/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3/zebra-rpc/src/methods/types/transaction.rs#L434-L514) appends a single 44-byte suffix. Height, pool tag and suffix share a 100-byte script budget. Changing that suffix updates the authorization digest while preserving the transaction ID. Verify both paths under [ZIP 229](https://zips.z.cash/zip-0229) and [ZIP 244](https://zips.z.cash/zip-0244).

**Case for native V7.** It follows Zebra's ordinary templates, supports post-quantum transparent payouts and reduces long-term reliance on legacy formats. [ZIP 248](https://zips.z.cash/zip-0248) places up to 94 bytes of miner data in the coinbase bundle. Changing those bytes changes the transaction ID. A V7 implementation must construct the commitment before authorization, rebuild affected proofs and roots, and define a separately versioned child verifier. [Zebra also treats disbursement heights specially](https://github.com/w-cash/wolf/blob/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3/zebra-rpc/src/methods/types/get_block_template.rs#L680-L694). Require V7 to pass the same proposal and solved-block tests before switching. A V7-capable child can independently accept V6 parent proofs.

## Changes required for the pilot

1. Assign fresh auxiliary ID, proof magic, leaf and payout domains in the [child](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/wcash-zcash-aux/src/commitment.rs) and [parent](https://github.com/w-cash/wolf/blob/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3/wcash-parent-template/src/commitment.rs) together. Keep the single-leaf tree. Freeze byte vectors. Replace [Wolf's cumulative legacy policy](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/wcash-zcash-aux/src/parent_rules.rs#L49-L90) with an explicit approved parent branch and format from child height 1. Enforce identical rules in normal sync, [checkpoint sync](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-consensus/src/checkpoint.rs#L605-L617) and job replay.
2. Bind an immutable child ID to its tip, transactions, reward and derived target. Have an independent Zcash validator check the exact parent proposal against the same predecessor. Refresh jobs on either tip change. Set the share threshold to capture every winner, persist qualifying work, submit independently and reconcile each payout after maturity. Fall back to fresh ZEC-only jobs during child outages. Retain pending results.
3. Run the upstream tests `alternating_nu8_private_and_ordinary_rpc_templates_keep_both_caches_isolated`, `private_nu8_rpc_template_passes_real_semantic_proposal_and_rejects_invalid_expiry`, `nu8_selected_v7_transaction_keeps_its_exact_template_bytes_and_roots` and `stored_nu8_v6_vectors_verify_without_solving`.
4. Repeat the local dual-winner test on a full Wolf child. Vary independent targets for single-chain wins. Exercise stale tips, duplicate submissions, two witnesses for one child ID, restarts, reorgs and payout recovery. Repeat with a physical ASIC and two independent pools. Defer launch difficulty and participation assumptions until these results are measured.
