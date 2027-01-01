# Legacy claim experiment

The [Bitcoin history fork](history.md) supersedes this proposal. These instructions document the older tests.

The node integration points below refer to [Wolf at `ab94883`][wolf] for a disposable prototype. The [node review](base-review.md) describes the production decision. The first end-to-end milestone is a local claim that produces a spendable Ironwood note, survives restart and reverses cleanly on a chain reorganization.

## Claims or direct import

The earlier test uses a one-time claim into Ironwood. A direct import would give holders a familiar experience with balances visible immediately and no separate membership proof. It would also require every full node to load the original outputs and correctly enforce Bitcoin witness programs, signature rules, timelocks and maturity on their first spend. Copying the scripts into a chain with different script semantics can invalidate the original spending conditions.

Claims concentrate those checks in one transaction type and let wallets compute membership proofs offline. They still need a Bitcoin-compatible verifier and a way to pay fees on tiny outputs. Publish the complete snapshot so a proof service outage cannot prevent claims. If common script types cannot authorize claims safely, keep those allocations reserved and revisit direct import before promising full coverage.

## Reproduce the Bitcoin fixture

Use Python 3, verified [Bitcoin Core 32.1 binaries][core] and the [v32.1 converter][converter]. From the `eq21/` directory, assuming those files are under `.local/core`, this loop generates two snapshots and compares them.

```sh
(
  set -e
  for run in first second; do
    python3 -I -B tools/regtest.py \
      --bin-dir .local/core/bitcoin-32.1/bin \
      --converter .local/core/utxo_to_sqlite.py \
      --out ".local/$run"
  done
  cmp .local/first/snapshot.json .local/second/snapshot.json
  cmp .local/first/audit.json .local/second/audit.json
)
```

[The extractor](../tools/regtest.py) starts a fresh regtest node with a fixed clock, no wallet, disabled peer networking and loopback-only RPC. The node creates its own temporary RPC cookie. The script removes the data directory on exit and refuses existing output directories. Its public test script is unsafe for real funds.

At height 102 the expected set contains two coinbase outputs of 5,000,000,000 satoshis each to the same native SegWit script. The height-1 reward has matured. The height-102 reward is still reserved. Intervening rewards use unspendable `OP_RETURN` scripts. The extractor compares converted rows against `gettxout`, reconciles the count and exact 10,000,000,000-satoshi total with `gettxoutsetinfo`, and verifies ancestry at height 202. It then regenerates the height-102 dump from the later tip and compares all bytes.

`snapshot.json` contains the two outpoints, their values in satoshis and each creation block’s preceding median time past (`prev_mtp`). The `confirmed_*` fields identify the evaluation tip. `audit.json` records Core’s statistics and two distinct Core commitments, the serialized UTXO hash and MuHash. Neither is a claim root. Repeating this experiment checks reproducibility on one implementation. Production still needs independent reconstruction.

## Freeze entitlements

Two independent teams should [export Bitcoin Core’s UTXO set][dump] at the same height H and block hash. Keep each transaction ID, output index, integer satoshi value, exact locking script, creation height and coinbase flag. Add median time past for the block preceding creation from independently verified headers for [relative locks][locks]. Publish byte order, lengths, sorting, tree shape and test vectors. Reject duplicates. Reconcile counts and totals against [Core’s indexed statistics][stats].

Commit the manifest, including Bitcoin network, block height and hash, eligibility rules, claim root, count and total, in the new genesis. Reserve one atomic unit per eligible satoshi, including every immature, locked or temporarily unsupported allocation. Later Bitcoin spends leave these rights unchanged. Each node must verify the initial reserve and root from a canonical manifest before admitting claims. Publish a reproducible Bitcoin-side check for the manifest and make the full data available for offline proof creation.

Before freezing production genesis, independently verify H remains an ancestor at Bitcoin height H+100. These 100 blocks are measured on Bitcoin. The child’s 25-second target has no effect on [Bitcoin coinbase maturity][maturity]. Halt and rebuild if H changed. This is a prelaunch check only. Validators never consult a live Bitcoin clock or RPC. Regtest can exercise earlier cutoffs and must reject any coinbase whose committed evaluation height is below creation height plus 100.

## Add a dedicated claim transaction

1. Allocate a fresh [branch ID][branch] and a distinct version and group ID based on [V6][v6]. Extend Wolf’s [vendored transaction parser and writer][wire], [digest logic][digest], [signature hash][signature] and [chain wrapper][wrapper]. Keep ordinary V6 bytes unchanged. Permit one claim input and an output-enabled Ironwood bundle with spends disabled. Disallow coinbase, ordinary inputs, transparent outputs and other pools.
2. In [shared block and mempool checks][verify], admit that version only on the new network after activation. Bound proof sizes, script work and aggregate block cost. Verify canonical leaf membership before expensive checks. Preserve the usual Ironwood proof and binding signature verification.
3. For regtest, support native P2WPKH via [BIP 322 Simple][bip322]. Sign a canonical claim message binding genesis, branch, snapshot root, Bitcoin outpoint and leaf, fee, expiry and all Ironwood payment effects. Include claim effects in the transaction ID and signature digest. Put membership and authorization witnesses in the authorization digest to avoid circular signing.

## Conserve value through a reorganization

**Snapshot value = positive Ironwood deposit + nonnegative miner fee.** For 100,000 units and an illustrative 10,000 fee, debit 100,000 from the reserve and credit 90,000 to Ironwood. Count the fee once through [block fee validation][fees]. The subsidy stays independent.

Represent the reserve in [value balances][balance], [block pool changes][block] and persisted state. Update [builder fees][builder], contextual [remaining value checks][remaining] and [ZIP 317 relay accounting][policy] together. Reject overflow and negative reserves.

Use a separate spent set keyed by snapshot root and outpoint. Mirror [nullifier checks][nf] across the [mempool][pool], candidate block, [branch insertion][fork], [rollback][rollback] and [finalized database batch][db]. Persist the spent marker, reserve change and note state atomically. Recheck disconnected transactions against the winning branch.

## Wallet and launch gates

Build a separate claim flow alongside [offline shielding][wallet]. Verify membership locally. Independently verify the recipient, amount, fee and expiry before requesting a Bitcoin wallet message signature. Never import a Bitcoin seed or request a spendable Bitcoin transaction. Explain that the source outpoint, amount and timing remain public. Custodians control claims for deposits they hold.

Before launch, test P2PK, P2PKH, nested SegWit, multisig, P2WSH and both Taproot paths against [Bitcoin Core][kernel]. Use BIP 322 Full where required. Enforce the original script’s full conditions plus payment authorization. A valid message signature alone cannot establish elapsed time. Freeze the lock evaluation height and [median time][time] in the manifest. Defer still-locked paths until an audited upgrade defines how their clocks advance. Keep unsupported scripts reserved. Decide small-output fees and publish script coverage by count and value.

Require tests for maturity at 99 and 100, altered paths, recipients and fees, wrong networks, duplicate claims across blocks, competing forks, restart, reindex, note recovery and a subsequent shielded spend.

[wolf]: https://github.com/w-cash/wolf/tree/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f
[dump]: https://bitcoincore.org/en/doc/32.0.0/rpc/blockchain/dumptxoutset/
[stats]: https://bitcoincore.org/en/doc/32.0.0/rpc/blockchain/gettxoutsetinfo/
[locks]: https://bips.dev/68/
[maturity]: https://github.com/bitcoin/bitcoin/blob/v32.0/src/consensus/consensus.h#L15-L16
[branch]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/vendor/zcash_protocol/src/consensus.rs#L750-L765
[v6]: https://zips.z.cash/zip-0229
[wire]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/vendor/zcash_primitives/src/transaction/mod.rs#L889-L943
[digest]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/vendor/zcash_primitives/src/transaction/txid.rs#L423-L465
[signature]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/vendor/zcash_primitives/src/transaction/sighash.rs#L53
[wrapper]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/transaction.rs#L51-L89
[verify]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-consensus/src/transaction.rs#L781-L855
[bip322]: https://bips.dev/322/
[fees]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-consensus/src/block.rs#L330-L371
[balance]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/value_balance.rs#L210-L217
[block]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/block.rs#L277-L296
[remaining]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-state/src/service/check/utxo.rs#L229-L249
[policy]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/transaction/unmined/zip317.rs#L140-L175
[nf]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-state/src/service/check/nullifier.rs#L104-L145
[pool]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebrad/src/components/mempool/storage/verified_set.rs#L324-L372
[fork]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-state/src/service/non_finalized_state/chain.rs#L1865-L1874
[db]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-state/src/service/finalized_state/zebra_db/shielded.rs#L639-L658
[wallet]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/wcash-wallet/src/wallet.rs#L5360-L5382
[core]: https://bitcoincore.org/bin/bitcoin-core-32.1/
[converter]: https://github.com/bitcoin/bitcoin/blob/v32.1/contrib/utxo-tools/utxo_to_sqlite.py
[kernel]: https://github.com/bitcoin/bitcoin/blob/v32.0/src/kernel/bitcoinkernel.h#L711-L735
[time]: https://bips.dev/113/
[builder]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/vendor/zcash_primitives/src/transaction/builder.rs#L1339-L1380
[rollback]: https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-state/src/service/non_finalized_state/chain.rs#L2034-L2043
