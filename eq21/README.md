# Equihash (EQ21) · Node implementation plan

**Start the private prototype from Wolf. Keep the production decision open until a supported Zebra build passes the same tests.** The proposed network shares Bitcoin history through the fork, inherits unspent outputs and adds a 21 million cap and Ironwood pool. Wolf supplies code only. No WEC or ZEC balances, development allocation, permanent tail emission or historical activation heights carry over.

This directory contains the experimental [eq21d](lab/src/bin/eq21d/main.rs) node and a separate [in-memory payment test](lab/tests/payment.rs). The node uses an isolated regtest protocol and compiles the [Wolf AuxPoW crate](../wcash-zcash-aux) in this fork. The [merged test](docs/mining.md#local-full-node-test) uses stock Zebra for Zcash validation and two experimental EQ21 validators for child blocks. The full Wolf daemon still needs an EQ21 network profile.

## Run locally

See the [continuous private bridge](docs/continuous.md) for post-withdrawal mining, the Bitcoin Core checkpoint reader, test results and limitations.

Start with the [Bitcoin history fork](docs/history.md). Run `cargo test --release --locked --bin eq21d fork:: -- --test-threads=1` for the direct-spend replay. The separate archive tool indexes output provenance. The following commands run the broader test suite, including the older claim experiment.

For an external Equihash miner, run the [two-block ASIC trial](docs/asic.md). Only the ASIC searches for solutions.

See the [Bitcoin history preview and public Testnet hardware trial](docs/testnet-hardware.md) for the separate parent-only checks.

## Legacy regression suite

From this directory, after installing the [prerequisites](docs/testing.md), run the following.

```sh
cargo fetch --locked
./tools/verify.sh --epoch --live
```

A Bitcoin holder authorizes one claim. A miner supplies Equihash work independently. Someone can claim without mining, or mine without owning BTC. A claim credits EQ21, leaves BTC untouched and conveys no right to redeem EQ21 for BTC.

The [regtest snapshot](lab/fixtures/snapshot.json) contains two 50-coin outputs at height 102. The first is claimed. After the 0.0001 EQ21 deposit fee, 49.9999 enters Ironwood. A second 0.0001 fee leaves 49.9998 at a transparent script. The two miner rewards equal 4.16686666 including fees. With the other 50 reserved, the total after block 2 equals 104.16666666. At 24 blocks the supply is 150. See [block data and results](docs/testing.md).

The early regtest fixture exercises the first Bitcoin subsidy era. At an illustrative mainnet height of 999,999 the first three 25-second subsidies would instead be 0.13020833, 0.13020833 and 0.13020834 EQ21. No production snapshot is selected.

## Decisions after independent review

| Question | Strongest case for each path | Decision and evidence that could change it |
|---|---|---|
| [Wolf or current Zebra](docs/base-review.md) | Wolf already handles auxiliary witnesses, block identity, relay and wallet domains. Zebra has a smaller upstream maintenance burden. | Use Wolf for a two-node experiment. Prefer supported Zebra for production unless Wolf demonstrates patch parity, an upgrade rehearsal and lower maintenance cost. A Zebra port must pass the same sync and mining tests. |
| [UTXO import or claims](docs/claims.md) | Import offers immediate balances but needs full Bitcoin spending semantics. Claims isolate those rules but require proof distribution and wallet support. | Replay Bitcoin history and spend inherited outputs directly. Require equivalent spending conditions and independent verification before launch. |
| [V6 or V7 parent coinbase](docs/mining.md) | Wolf has solved V6 examples and private template support. Standard Zebra uses V7 with different commitments. | The isolated V6 trial passed on both chains. Qualify V7 separately. The Zebra 8.0.1 reference stops after height 3,777,123. Require a supported parent release before public mining. |
| [Bitcoin schedule or inherited emission](docs/supply.md) | Wolf's existing schedule is operationally familiar but incompatible with the cap. | Map 24 child rewards to each subsequent Bitcoin subsidy. Lock the schedule to H. No live BTC feed, new premine, recycled claims or top-up to exactly 21 million. |

## Remaining work for a full node

1. **Reproduce the source baselines.** Keep the [Wolf child](https://github.com/w-cash/wolf/tree/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f), [private Zcash parent](https://github.com/w-cash/wolf/tree/7ac35e459b8e47e992ec6fe4638cb59fa2433ec3) and an independent supported Zebra validator separate. Record dependency trees, upstream consensus fixes, compiler versions and fixture results. The child NU8 adapter alone does not update the whole child stack.
2. **Port the prototype to two full nodes.** Start at [network selection](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/parameters/network.rs#L202-L290), [genesis identity](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/wcash-genesis/src/lib.rs) and [block construction](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/block/genesis.rs). Isolate network magic, peer seeds, paths, ports, wallet derivation, address prefixes, signature branch, chain ID, checkpoints and parent policy. Reject foreign data on both full and checkpoint sync. Verify the Bitcoin prefix and empty initial note tree.
3. **Move the budget into consensus.** Match the [Rust reference](model/src/lib.rs) in validators, block templates, wallet fees and RPC. Pin the Bitcoin fork hash at activation. At every block independently reconcile inherited and new public outputs, net shielded pool and retired amounts. Reject a one-unit surplus or deficit. Publish a verifier before announcing H.
4. **Port the direct spend and payment flow.** Reconstruct Bitcoin history on disk. Validate inherited spending conditions with chain-specific signatures. Bind fees, recipients and Ironwood effects. Implement mempool conflicts, per-branch outpoints and nullifiers, database undo, wallet rescans and backup recovery. Reorganize across both new blocks and reindex from scratch.
5. **Run merged mining in parallel with steps 3–4.** Use the [pool acceptance matrix](docs/mining.md). Extend the two-block demonstration to a full child network. Exercise single-chain wins, payout recovery, stale shares, difficulty adjustment, competing branches and a supported parent upgrade. Two valid witnesses for one child must earn one reward.
6. **Qualify a public testnet.** Reconstruct the fork UTXOs with two independent implementations, measure verification costs at scale, test SegWit, legacy, Taproot, multisig, timelocks and custodial cases, and publish exclusions. Prove that a holder can sign a direct payment offline without sharing a BTC seed. Obtain independent wallet and consensus reviews, test actual ASICs and multiple pools, and measure participation. Review [historical supply failures](docs/precedents.md) before deciding on mainnet.

**First release gate.** Two distinct nodes must agree on the same inherited outpoints, shielded spend, miner payout and rollback without trusting the original fixture builder. All production branches remain conditional on that result.

The inherited outpoint, value and deposit timing are publicly observable. A later fully shielded payment has different privacy properties. [Ironwood recovery](https://zips.z.cash/zip-2005) still depends on a future protocol. Neither post-quantum shielded security nor universal Bitcoin script support is assumed.
