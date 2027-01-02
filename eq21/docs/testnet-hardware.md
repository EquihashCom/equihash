# Private Bitcoin testnet preparation

## What the first test should prove

The intended chain keeps the original Bitcoin blocks, transaction IDs and spending conditions through an agreed block height and hash. The first new Private Bitcoin block extends that hash. An unspent Bitcoin output at that boundary becomes an outpoint on both chains. A later Bitcoin spend has no effect on Private Bitcoin. Each new Private Bitcoin signature must be valid only on its intended chain. The [two-block regtest](history.md) exercises a limited version of that design.

Give the wallet two ways to receive on the same network. A transparent address supports public payments. A Private Bitcoin shielded address allows someone to send directly into the shielded pool, including from an inherited output. A person can also shield to their own address, send privately, or withdraw to a Private Bitcoin transparent address. Reject addresses belonging to other networks. Preserve the original script for every inherited output even if the wallet displays a new address prefix.

For a transparent payment, a history lookup should show the inputs, original Bitcoin block, output index, amount, locking script and subsequent spend. For shielding, the public history should stop at the deposit. A withdrawal is a new transparent output. The explorer must never assert which deposit funded a withdrawal. Timing, fees and amounts can still be identifying. Spending should use dedicated test keys on the rehearsal chain. Never import Bitcoin mainnet keys into prototype software.

## Historical balance preview

[The read-only preview](../tools/preview_btc170.py) replays Bitcoin mainnet blocks 0 through 170 in memory via the [archive reader](../tools/archive.py). It checks raw headers and transaction bytes, reconstructs unspent outputs, excludes the genesis reward, verifies the early payment and accounts for coinbase maturity. It emits no importable state. It can run during initial download once those blocks are present. The [full archive](host.md) still requires a synchronized node and a separate verification pass.

From the eq21 directory, under an account with local read access to the intended Bitcoin Core data directory, run

```sh
python3 -IB tools/preview_btc170.py --datadir "$BITCOIN_DATADIR"
```

Height 170 is a reproducible test case. It sets no launch date or fork height.

## Separate public Zcash Testnet hardware trial

[The hardware probe](../tools/testnet_probe.py) sends a ZIP 301 job for a Zcash Testnet block. Its coinbase contains the ASCII tag `BTC170:` and the full displayed hash of that Bitcoin block. Reading back the exact block and checking its height in Zebra proves that the tag appeared on the active Testnet branch at that moment. This test gives no claim to funds and supplies no Private Bitcoin block, spend authorization or merged-mining proof.

The broker expects a dedicated, synced Zebra Testnet node on loopback with authenticated RPC, the tag in its coinbase data, a disposable test-only reward address and internal mining disabled. Keep the broker cookie and local evidence private. Use separate OS accounts for the broker and the internet listener. Restrict TCP 3334 to one IPv4 source at the firewall and in the listener. Plaintext worker labels are public. Never send RPC credentials over Stratum.

1. Verify the node against the signed Testnet snapshot checkpoint, active peers, a recent tip, current template, correct target, exact tag and a successful proposal check. A valid proposal has no solved work yet.
2. Require the [external connection check](../tools/check_testnet_probe.py) to see the same tip, timestamp and target. Only then connect the Z15 using worker `btc170.z15` and password `x`. Keep a backup pool.
3. Only a full parent-target solution is submitted. There is no easier share accounting or 25-second guarantee. Preserve the candidate before submission. If a pending record remains, reconcile the exact block hash with Zebra before any further action. An accepted record ends the one-block trial.

Run the offline broker and wire tests with `python3 -IB tools/test_testnet_probe.py`. They simulate RPC and reuse a saved private vector. A passing test suite supplies no evidence of a public block. The [private two-block test](asic.md) and [merged mining plan](mining.md) are separate.
