#!/usr/bin/env python3
"""Exercise inherited outpoints across a Bitcoin regtest to EQ21 fork."""

import argparse
import contextlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
BTC = runpy.run_path(str(HERE / "bitcoin_history.py"))
ZEC = runpy.run_path(str(HERE / "merged.py"))
LIVE = ZEC["LIVE"]
check = ZEC["check"]
H = BTC["HEIGHT"]
HISTORY = BTC["FIXTURE"]


def exercise(args, root):
    def run(command, directory, *rest, reject=False):
        result = subprocess.run([args.bin, "fork-" + command, directory, *rest],
                                capture_output=True, stdin=subprocess.DEVNULL, timeout=90)
        if reject:
            check(result.returncode == 1, "invalid block accepted or process crashed")
            return None
        check(result.returncode == 0, f"{command} failed {result.stderr[:250]!r}")
        return json.loads(result.stdout)

    btc = BTC["verify"](args.core, HISTORY)
    a, b, audit = (root / name for name in ("sender", "receiver", "audit"))
    start = run("init", audit, HISTORY)
    check(start["tip"] == btc["tip"] and start["height"] == H and start["issued"] == 0
          and start["initial"] == start["transparent"] == btc["amount"], "wrong fork state")
    expected = {f"{c['txid']}:{c['vout']}": (c["amount"], c["script"], c["coinbase"])
                for c in btc["outputs"]}
    actual = {c["outpoint"]: (c["value"], c["script"], c["coinbase"]) for c in start["utxos"]}
    check(expected == actual and len(expected) == 3, "inherited UTXOs differ from Bitcoin Core")
    print(f"PASS Bitcoin Core 32.1 and EQ21 agree on all 103 blocks and 3 UTXOs at {btc['tip']}")
    states = [start]

    def verify(slot, data, valid):
        height = H + slot
        block = json.loads(data)
        check(block["height"] == height and block["previous"] == states[-1]["tip"]
              and block["timestamp"] == states[-1]["timestamp"] + 25, "wrong chain boundary")
        (audit / f"{height}.json").write_bytes(data)
        state = run("status", audit, reject=not valid)
        if valid:
            check(state["height"] == height and state["initial"] == start["initial"]
                  and state["nullifiers"] == 2 * slot
                  and state["shielded"] == (1_999_980_000 if slot == 1 else 0)
                  and state["issued"] == slot * 208_333_333
                  and state["rewards"] == state["issued"] + (slot + 1) * 10_000
                  and state["transparent"] + state["shielded"] == state["initial"] + state["issued"],
                  "fork ledger mismatch")
            states.append(state)
        return state

    with contextlib.ExitStack() as stack:
        enter = stack.enter_context
        validator = enter(ZEC["zebra"](args.stock, root / "validator", ZEC["port"]()))
        ZEC["initialize"](validator)
        prev = ZEC["GENESIS"]
        relay = None
        if args.template:
            peer_port = ZEC["port"]()
            seed = enter(ZEC["zebra"](args.stock, root / "seed", peer_port))
            provider = enter(ZEC["zebra"](args.template, root / "provider", ZEC["port"](), peer_port))
            for api in (seed, provider):
                ZEC["initialize"](api)
            relay = provider, seed
            check(run("init", a, HISTORY) == start, "source Bitcoin state mismatch")
            stamp = ZEC["prepare"](provider, root / "job1", 1, prev)
            print("PASS peer-synced Zebra template ready, PoW enabled")
            deadline = time.monotonic() + 200
            sender = enter(LIVE["child"](args.bin, "fork-send", a, root / "job1"))
            address = LIVE["endpoint"](sender, deadline)
            receiver = enter(LIVE["child"](args.bin, "fork-redeem", b, address, root / "job2"))
            ZEC["wait_for"](b / HISTORY.name, (sender, receiver))
            check(run("status", b) == start, "peer did not reconstruct the Bitcoin ledger")
            print("PASS empty receiver downloaded and verified genesis through 102 before EQ21")
        for slot in (1, 2):
            name = f"{H + slot}.json"
            if args.template:
                if slot == 2:
                    ZEC["prepare"](provider, root / "job2", slot, prev, stamp)
                path = (a if slot == 1 else b) / name
                ZEC["wait_for"](path, (sender, receiver))
            else:
                path = args.replay / name
            with path.open("rb") as stream:
                data = stream.read(32769)
            check(len(data) <= 32768, "oversize EQ21 block")
            if slot == 1 and args.replay:
                stamp = int.from_bytes(bytes.fromhex(json.loads(data)["work"])[140:144], "little")
            prev = ZEC["submit"](validator, args.bin, audit, data, prev, slot, stamp, relay, verify)
            stamp += 25
        if args.template:
            left, log_a = LIVE["finish"](sender, "sender", deadline)
            right, log_b = LIVE["finish"](receiver, "receiver", deadline)
            delta = LIVE["sync"]["publication_interval"](log_a + log_b)
            check(left == right == states[2] == run("status", a) == run("status", b),
                  "different final states")
            for name in (HISTORY.name, "103.json", "104.json"):
                check((a / name).read_bytes() == (b / name).read_bytes() == (audit / name).read_bytes(),
                      "public history mismatch")
            print(f"PASS both EQ21 nodes replayed identical histories, interval {delta / 1000:.3f}s")
    replica = root / "late"
    with LIVE["child"](args.bin, "fork-serve", audit) as node:
        deadline = time.monotonic() + 90
        address = LIVE["endpoint"](node, deadline)
        check(run("sync", replica, address) == states[2], "late node state mismatch")
        check(LIVE["finish"](node, "archive peer", deadline)[0] == states[2], "server diverged")
    check(run("status", replica) == states[2], "late node restart failed")
    for name in (HISTORY.name, "103.json", "104.json"):
        check((replica / name).read_bytes() == (audit / name).read_bytes(), "late node bytes differ")
    print("PASS empty third peer synced both eras through H104 and restarted")
    source = btc["source_txid"] + ":0"
    send = btc["txid"] + ":0"
    shield = btc["txid"] + ":1"
    check(run("trace", audit, source)["spent_by"]["txid"] == btc["txid"], "wrong BTC source")
    for op, kind in ((send, "transparent"), (shield, "shield")):
        row = run("trace", audit, op)
        check(row["inputs"] == [source] and row["spent_by"]["height"] == 103
              and row["spent_by"]["kind"] == kind and not row["unspent"], "wrong direct spend")
        print(f"PASS H1 {source} -> H102 {op} -> H103 {kind}")
    outputs = {u.get("kind"): u for u in states[2]["utxos"]}
    check(outputs["transparent"]["value"] == 2_999_990_000 and outputs["transparent"]["inputs"] == [send]
          and outputs["withdrawal"]["value"] == 1_999_970_000
          and outputs[None]["outpoint"] == btc["coinbase_txid"] + ":0", "wrong final outputs")
    print("PASS 29.9999 transparent, 19.9998 shielded, 19.9997 withdrawn, immature reward preserved")
    probe = run("probe", audit)
    control = BTC["verify"](args.core, HISTORY, probe)["probe"]
    check(not control["allowed"] and control["bitcoin_control_accepted"], "cross-chain replay")
    print(f"PASS Core rejected EQ21 signature, accepted Bitcoin signature for same txid {control['txid']}")
    if args.save:
        args.save.mkdir()
        for name in ("103.json", "104.json"):
            (args.save / name).write_bytes((audit / name).read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("bin", "core", "stock"):
        parser.add_argument("--" + name, type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--template", type=Path)
    group.add_argument("--replay", type=Path)
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    args.stock = args.stock.resolve(strict=True)
    if args.template:
        args.template = args.template.resolve(strict=True)
        check(not args.stock.samefile(args.template), "use a separate stock validator")
    check(not args.save or (args.template and not args.save.exists()), "choose a new directory")
    with tempfile.TemporaryDirectory(prefix="eq21-history-") as temp:
        exercise(args, Path(temp))


if __name__ == "__main__":
    main()
