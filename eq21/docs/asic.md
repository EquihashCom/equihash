# Two-block ASIC trial

Use one external Equihash (200,9) device to supply work for the [Bitcoin regtest fork](history.md). The [bridge](../tools/asic_pair.py) distributes ZIP 301 jobs, runs validators and checks a second EQ21 node. It has no solver. Bitcoin Core's mainnet archive can sync independently. The bridge has no access requirement for Bitcoin Core, private wallets or RPC credentials.

## Scope of the proof

The Bitcoin prefix ends at regtest height 102. The bridge pins the two public child transactions, proofs, recipients and private NU8 V6 parent coinbases from the [fork vectors](../lab/fixtures/fork). It clears the saved work, refreshes the parent time, assigns a random four-byte nonce prefix and rebuilds the second parent tip and history commitment from the accepted first block. Both EQ21 child IDs remain fixed because they exclude the work. Use the two **parent hashes** to distinguish trials.

| Child | Private Zcash parent | Expected EQ21 ledger change |
| --- | --- | --- |
| 103 | 1 | Spend two Bitcoin test outputs directly. Pay 29.9999 and shield 19.9998. |
| 104 | 2 | Withdraw 19.9997 after the fee. Shielded balance returns to zero. |

The child timestamps advance 25 seconds in simulated time. At 420,000 solutions per second the share filter targets one submission per 10,500,000 solutions on average. Each arrival is random. Validation, connection time and job changes add delay. The filter is stricter than both private targets so every valid trial share should qualify for both chains. This experiment does not measure public difficulty, test public Zcash inclusion or pay anyone.

## Run from the eq21 directory

Use the [stock Zebra build](mining.md#replay-the-saved-work) with a private test network. The harness briefly opens loopback-only RPC without cookie authentication. Use a trusted, isolated test host. Run under an unprivileged account. Set STOCK to the absolute path of the verified zebrad binary.

```sh
cargo build --release --locked --bin eq21d
export EQ21D="$PWD/target/release/eq21d"
export ZEBRAD="${STOCK:?set STOCK first}"
export RAYON_NUM_THREADS=1
python3 -IB tools/test_asic_pair.py
```

Require the two-validator test to run. It replays saved solutions at a relaxed target over an in-memory socket, checks rejection of altered work and compares peer data. Only the test injects a deterministic nonce and time. Keep these results separate from external ASIC submissions.

The default listener accepts loopback connections only. To use a remote worker, first restrict inbound TCP port 3333 to the miner's single public IPv4 address at the firewall. Set POOL_IP to the server's assigned IPv4 address and MINER_IP to that same allowed source. Keep RPC, databases and SSH credentials off the miner. The protocol is plaintext and the worker label and literal x are public placeholders. Anyone sharing the allowed egress IP can connect. Stop the listener before changing the allowed address.

```sh
umask 077
python3 -IuB tools/asic_pair.py --bin "$EQ21D" --stock "$ZEBRAD" \
  --state "$HOME/asic-run" --bind "${POOL_IP:?}" --allow "${MINER_IP:?}" --port 3333
```

Use `stratum+tcp://<server-address>:3333`, worker `eq21.z15` and password `x`. Preserve the device's original pool and failover settings. The listener exits after two accepted blocks. A device may return to a fallback pool automatically.

## Evidence and recovery

- A job or a successful authorization proves connectivity only. Require two distinct `dual_accept` events. Each records the parent hash returned by EQ21, verified by submitting the same bytes to stock Zebra with PoW enabled and reading back its best block.
- Require `peer_synced` after the listener closes. The bridge starts separate serving and receiving EQ21 processes, compares both tips, every file and the full ledger, and traces both inherited outputs on the receiving node. Balances in the events are integer atomic units.
- Preserve the state directory. Restart with the same path to revalidate saved blocks, resume a partial pair or repeat the peer check. A `restored` event records previous work. If validation fails, inspect the files and logs before proceeding. Use a separate empty directory for another trial.

For public testnet, qualify a supported parent daemon and a live coinbase template path, arbitrary heights, independent chain tips and targets, and stale job recovery. Exercise child-only and parent-only wins before accepting public workers. See the [mining plan](mining.md) and [Bitcoin archive plan](host.md).

## Recorded Linux replay

On 2027-01-02 the release build of `eq21d` and stock Zebra 8.0.1 passed all six tests above in 44.091 seconds. Both validators rejected an altered solution below both targets. The peer reached height 104 with a withdrawal of 1,999,970,000 atomic units, zero shielded balance and 416,696,666 in cumulative test miner rewards including fees.

| Child height | Saved private parent hash |
| --- | --- |
| 103 | `1177c3905396d93b87358285b8d3caa7132406f6e32c3d5672c63bfa76ff7cef` |
| 104 | `32b4d80d4d608e315b9745b972e6fb97a9db1a38317c098ca3fd687ef852f2f3` |

A separate TCP client connected over the internet, authorized, received two fresh jobs 30 seconds apart and observed errors 20 and 21 for malformed and stale submissions. A second source address was blocked by the firewall. This connectivity check submitted no valid ASIC work.
