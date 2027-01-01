# Continuing Bitcoin issuance on a 25-second chain

The [history fork](history.md) inherits one atomic unit per unspent satoshi. A coin has 100,000,000 units. All inherited value counts against the cap. There is no second genesis payout. Future mining rewards follow Bitcoin's remaining subsidy schedule. Equihash determines valid work. The new chain determines its own rewards.

## Exact mapping

Let H be the last shared Bitcoin height. Let k be the number of EQ21 blocks after H. The first new block has absolute height H + 1 and k = 1. At a 25-second target, 24 child blocks share one 600-second Bitcoin interval’s subsidy. The model computes each block’s share in integer atomic units.

```text
n = H + 1 + floor((k − 1) / 24)
i = (k − 1) mod 24
e = floor(n / 210000)
B = 5000000000 >> e           # zero for e >= 64
subsidy(k) = floor(B × (i + 1) / 24) − floor(B × i / 24)
```

The 24 increments add to B. For a one-unit subsidy, the first 23 child blocks pay zero subsidy and block 24 pays one unit. After the final subsidy, miners receive only fees. A complete halving interval is 5,040,000 child blocks. The first interval depends on H. Compute all subsidies from H and child height alone. Actual times on the two chains will diverge.

The reference uses Bitcoin Core's [mainnet constants](https://github.com/bitcoin/bitcoin/blob/v32.1/src/kernel/chainparams.cpp#L100-L130), [subsidy function](https://github.com/bitcoin/bitcoin/blob/v32.1/src/validation.cpp#L1675-L1686) and [supply test](https://github.com/bitcoin/bitcoin/blob/v32.1/src/test/validation_tests.cpp#L50-L61).

## Example only · H = 999,999

| Quantity | Result |
|---|---:|
| First represented Bitcoin height | 1,000,000 |
| Child blocks 1–1,200,000 | 0.13020833, 0.13020833, 0.13020834 repeating |
| First 24 blocks combined | 3.12500000 |
| Child blocks 1,200,001–1,200,003 | 0.06510416, 0.06510417, 0.06510417 |
| Total subsidy after the snapshot | 812,499.97690000 |
| Last positive child subsidy | Block 142,320,000 |
| Maximum lifetime amount | Verified reserve + 812,499.97690000 |

Bitcoin's schedule sums to 20,999,999.97690000 including the [unspendable genesis reward](https://github.com/bitcoin/bitcoin/blob/v32.1/src/kernel/chainparams.cpp#L55-L67). Actual UTXOs exclude that reward and may total less for other reasons. Keep the difference unissued. Never top up to exactly 21 million or recycle unclaimed amounts.

The [payment test](../lab/tests/payment.rs) uses the [regtest fixture](claims.md#reproduce-the-bitcoin-fixture) at H = 102. Applying the proposed schedule at this early height gives 208,333,333 units in each of the first two blocks and 208,333,334 in the third. The first two miner outputs each include a 10,000-unit fee, bringing each to 208,343,333. These amounts are illustrative. The test exercises subsidy accounting without measuring block arrival times.

## Consensus checks

1. Require the verified initial reserve plus all future rewards to be at most 2,100,000,000,000,000 units. Reject any reserve larger than the scheduled subsidy through H less the 50 BTC genesis reward. These bounds supplement independent verification of every snapshot record.
2. For each block require coinbase value to equal subsidy plus fees. Include transparent and Ironwood values once. The proposed profile has no slow start, permanent tail, foundation payout, lockbox or other issuance.
3. At every accepted tip check that the transparent UTXOs (including inherited outputs), net Ironwood pool and any permanently retired value sum to the initial reserve plus cumulative new subsidies. Define retired value precisely in consensus. It must be derivable from actual transactions and cannot be a balancing adjustment. Fees only transfer value. Verify the same totals after disconnect, replay and reindex.
4. Use checked integer operations. Test zero-subsidy blocks with and without fees, overspending by one unit, underpayment, nonexistent inputs and duplicate fees.

## Wolf implementation points

- Add the new schedule to [subsidy dispatch and halving queries](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/parameters/network/subsidy.rs#L505-L593). Existing regtest starts from a different reward. Exclude the [fixed allocation](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/parameters/network/subsidy/wcash_foundation.rs) from the new profile.
- Check [amount bounds](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-chain/src/amount.rs#L607-L635). The inherited build has a large aggregate representation and a separate 21 million transaction limit. Neither enforces the lifetime budget.
- Have [block validation](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-consensus/src/block/check.rs#L487-L580), [template creation](https://github.com/w-cash/wolf/blob/ab94883a3d72ee4c0c899d5bbd5c2db11152a04f/zebra-rpc/src/methods/types/get_block_template.rs) and subsidy RPCs call one implementation. Test against [the independent offline vectors](../model/src/lib.rs).
