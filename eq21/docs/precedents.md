# What earlier launches teach a Bitcoin balance fork

**Start with a public test of the supply rules.** The closest projects demonstrate different parts of the idea. The biggest unanswered question is whether independent operators can reproduce every Bitcoin entitlement and verify that each can be claimed only once.

## Bitcoin Private (BTCP) — the closest distribution

In 2018, Bitcoin Private offered one BTCP per BTC or ZCL across two snapshots. Its [legacy node](https://github.com/BTCPrivate/BitcoinPrivate-legacy/blob/70282894fcd3b1560adf9b36c9b4b74baaf5996e/src/chainparams.cpp#L76-L167) used Equihash (200,9) at launch. The team [acknowledged 2.04 million extra BTCP](https://bitcoinprivate.medium.com/bitcoin-private-post-jan-2019-hard-fork-summary-44275bbcba2c) created during the import. Its [account of the January 2019 fork](https://bitcoinprivate.medium.com/coinburn-and-the-new-dev-path-forward-77319b27eebe) describes invalidating all remaining shielded balances, including legitimate funds. The developers also paused an attempt to combine newer Bitcoin and Zcash code after months of compatibility problems.

Publish the Bitcoin block hash, eligibility rules, output count, total satoshis and commitment. Require two independent builds to agree. Test that every claim reduces the unclaimed reserve by exactly its gross value, that duplicate claims fail and that reversing a block restores both the reserve and the right to claim.

## ANON — the difference between counting and claiming

[ANON](https://github.com/anonymousbitcoin/anon/blob/master/README.md) also combined Bitcoin and Zclassic outputs. Its [snapshot tool](https://github.com/anonymousbitcoin/UTXO-DUMP) offered a SegWit conversion for chains without native support.

Preserve each original locking script. Report the number and value of outputs that holders can actually claim, broken down by script type. Test SegWit, Taproot, multisig and time locks before promising full coverage.

## Bitcoin Gold (BTG) — keeping Bitcoin history

[Bitcoin Gold’s first independent block](https://github.com/BTCGPU/BTCGPU/wiki/Technical-Spec) was 491,407. Its developers changed the header, difficulty rules and transaction signatures for replay protection. They later switched to Equihash (144,5).

Keeping Bitcoin history requires validating the old rules too. For a balances-only launch, use a new genesis and a separate signing domain. Test that a claim cannot spend BTC.

See the [mining plan](mining.md) for how Wolf's existing source can be adapted for a new network.
