# Choosing a node for EQ21

**Earlier decision checkpoint · 1 January 2027.** Demonstrate the first end-to-end payment on a disposable Wolf child. In parallel, prepare a clean branch from a supported Zebra release as the preferred production base. Decide before committing to a public testnet or freezing the wire format. Wolf can earn the production role by demonstrating equivalent security patches, a successful upgrade rehearsal and a smaller ongoing maintenance burden.

## What each base buys

[Wolf’s child at ab94883](https://github.com/w-cash/wolf/tree/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f) already combines transparent payments, Ironwood and merged mining. It handles [block identity independent of mining proof](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/block/hash.rs#L96-L137), [verification during checkpoint sync](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-consensus/src/checkpoint.rs#L600-L623) and [wallet signing for a distinct network](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/wcash-wallet/README.md). A Zebra port must preserve all three, plus peer relay, candidate tracking, restart recovery and proof submission. Copying the proof verifier covers only part of that work.

Zebra offers a shorter path from an upstream fix to a reviewed child release. The [Wolf lockfile](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/Cargo.lock) contains three versions each of `zebra-chain`, `orchard`, `halo2_proofs`, `zcash_primitives` and `zcash_protocol`. Its [local overrides](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/Cargo.toml#L202-L232) include historical parent compatibility code. A new chain has no old WEC blocks to replay. [Zebra’s lockfile](https://github.com/ZcashFoundation/zebra/blob/ffb797028f9559fe330ee87f40d23068174cd834/Cargo.lock) has one of each, respectively 20.0.0, 0.17.0, 0.4.2, 0.32.0 and 0.12.0. Count actual runtime dependencies with Cargo before comparing maintenance costs.

Preserve upstream Ironwood circuits, verification keys and note formats. Keep EQ21 changes reviewable in separate patches for network and wallet domains, allowed transaction versions and pools, issuance, [direct inherited spends](history.md) and merged mining. Both candidates need Bitcoin history validation and atomic UTXO accounting. Drop both networks’ existing reward schedules, recipients and checkpoints from the child. Test every independent chain rule. An upstream review cannot cover these changes.

## Upgrade boundaries

[Zebra v8.0.1](https://github.com/ZcashFoundation/zebra/releases/tag/v8.0.1) is the latest stable release checked. It includes the [7.2.0 Ironwood verifier fix](https://github.com/ZcashFoundation/zebra/security/advisories/GHSA-64rh-c68m-hq57) and [8.0.0 RPC fixes and shielded pool controls](https://github.com/ZcashFoundation/zebra/releases/tag/v8.0.0). Review the later [address index consistency fix](https://github.com/ZcashFoundation/zebra/pull/12841) separately. It landed after this tag. Keep a per-advisory record of applicable commits, backports and regression tests. Wolf’s version strings alone cannot establish patch status.

The [private Zcash template node at 7ac35e4](https://github.com/w-cash/wolf/blob/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3/docs/wcash-nu8-parent-recovery.md) tracks Zebra 8.0.1. [Wolf’s NU8 child update](https://github.com/w-cash/wolf/pull/80) adds parent compatibility. Private jobs still require v5/v6 coinbases alongside ordinary v7 transactions. [Reported parent tests](https://github.com/w-cash/wolf/pull/79) used a transparent payout and an empty mempool. Upgrade the template node and independent Zcash validator before the last supported Zcash block, 3,777,123, expected around 12 January 2027. Keep that cutoff intact on the parent. Give EQ21 its own upgrade schedule.

## Reproduce the baselines

These are proposed checks for separate clean checkouts at the linked commits, with their pinned Rust toolchains and [native build prerequisites](https://github.com/ZcashFoundation/zebra/blob/ffb797028f9559fe330ee87f40d23068174cd834/book/src/user/install.md). Run each group from its checkout root. The lab compiled Wolf's auxiliary proof library with the default Zebra feature disabled. Full upstream node builds remain untested.

```sh
# Zebra ffb7970
cargo build --locked --release -p zebrad --bin zebrad
cargo tree --locked -p zebrad --edges normal --duplicates
cargo test --locked -p zebra-chain -p zebra-consensus --lib ironwood

# Wolf child ab94883
cargo build --locked --release -p zebrad --bin zebrad --features wcash-consensus
cargo tree --locked -p zebrad --features wcash-consensus --edges normal --duplicates
cargo test --locked -p wcash-zcash-aux -p wcash-zec-parent-nu8 --lib

# Wolf parent 7ac35e4
cargo build --locked --release -p zebrad --bin zebrad
cargo test --locked -p wcash-parent-template -p zebra-rpc --lib
```

## When to switch or stop

Run the same fixtures on both candidates. Require a restored wallet to spend a claimed note, a reorganization to restore the reserve, and two distinct valid mining proofs for one block to produce one reward. Check full validation, checkpoint sync and peer relay. Rehearse the next supported parent release with a populated mempool, shielded payout and independent proposal validation. Record review hours, patches carried and state migration results.

Retire Wolf as a production candidate if patch coverage remains uncertain or the rehearsal fails. Hold the Zebra port if it loses any of those behaviors. If neither passes, continue on isolated networks.
