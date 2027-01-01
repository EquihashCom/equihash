#!/usr/bin/env python3
"""Drive two real chainwork reorgs across a pinned EQ21 regtest boundary."""

import argparse
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
BTC = runpy.run_path(str(HERE / "bitcoin_history.py"))
archive = runpy.run_path(str(HERE / "archive.py"))["archive"]
check = BTC["check"]
H, TIP = BTC["HEIGHT"], BTC["TIP"]


def node(binary, command, directory, *args, reject=False):
    result = subprocess.run([binary, "fork-" + command, directory, *args],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if reject:
        check(result.returncode == 1 and b"wrong Bitcoin fork point" in result.stderr,
              f"Expected an EQ21 anchor rejection, got {result.stderr[:200]!r}")
        check(not directory.exists() or not any(directory.iterdir()), "Foreign history installed")
        return
    check(result.returncode == 0, f"EQ21 {command} failed {result.stderr[:200]!r}")
    return json.loads(result.stdout)


def connect(rpc, other, start, stop):
    """Relay valid blocks by RPC. Bitcoin Core alone chooses the active tip."""
    old = rpc("getbestblockhash")
    check(rpc("getblockhash", start - 1) == other("getblockhash", start - 1),
          "Missing common parent")
    check(rpc("getblockhash", start) != other("getblockhash", start), "No competing fork")
    winner = other("getblockhash", stop)
    check(int(other("getblockheader", winner)["chainwork"], 16)
          > int(rpc("getblockheader", old)["chainwork"], 16), "Expected strictly more work")
    for height in range(start, stop + 1):
        raw = other("getblock", other("getblockhash", height), 0)
        verdict = rpc("submitblock", raw)
        # Core can defer validation of a side branch until it has more work.
        check(verdict is None or (height < stop and verdict == "inconclusive"),
              f"Competing Bitcoin block {height} rejected with {verdict}")
    check(rpc("getbestblockhash") == winner and rpc("getblockheader", old)["confirmations"] == -1,
          "Core did not disconnect the old tip")


def reject_resume(rpc, path, anchor, reason):
    before = path.read_bytes()
    try:
        archive(rpc, path, "regtest", H, anchor)
    except ValueError as error:
        check(str(error) == reason, f"Unexpected rejection {error}")
    else:
        raise ValueError("Archive accepted a conflicting fork")
    check(path.read_bytes() == before, "Rejected resume changed the archive")


def exercise(root, binary, bin_dir, rpc):
    raw = BTC["generate"](rpc)
    original = BTC["inspect"](rpc)
    check(raw == BTC["FIXTURE"].read_bytes(), "Regenerated Bitcoin history differs")
    txid = original["txid"]
    payment = rpc("getblock", TIP, 2)["tx"][1]["hex"]
    source, ledger = root / "original.hex", root / "ledger"
    source.write_bytes(raw)
    base = node(binary, "init", ledger, source)
    check(base["height"] == H and base["tip"] == TIP and base["initial"] == original["amount"],
          "Wrong inherited ledger")
    for height in (H + 1, H + 2):
        name = f"{height}.json"
        (ledger / name).write_bytes((BTC["FIXTURE"].parent / "fork" / name).read_bytes())
    frozen = node(binary, "status", ledger)
    check(frozen["height"] == H + 2 and frozen["bitcoin_tip"] == TIP, "Wrong EQ21 tip")

    def unchanged():
        check((ledger / BTC["FIXTURE"].name).read_bytes() == raw, "Bitcoin prefix changed")
        check(node(binary, "status", ledger) == frozen, "EQ21 state changed with Bitcoin")
        for index, kind in enumerate(("transparent", "shield")):
            trace = node(binary, "trace", ledger, f"{txid}:{index}")
            check(trace["block"] == TIP and not trace["unspent"]
                  and trace["spent_by"]["kind"] == kind and trace["spent_by"]["height"] == H + 1,
                  "EQ21 spend provenance changed")

    partial = root / "partial.db"
    saved = archive(rpc, partial, "regtest", H, TIP, limit=H)
    check(saved["height"] == H - 1 and not saved["complete"], "Unexpected archive prefix")
    unchanged()

    # Spend one inherited outpoint on Bitcoin after the split. This is a
    # separate Bitcoin transaction signed only by the public regtest vector.
    address = rpc("getblock", TIP, 2)["tx"][1]["vout"][0]["scriptPubKey"]["address"]
    unsigned = rpc("createrawtransaction", [{"txid": txid, "vout": 0}], {address: "29.9999"})
    signed = rpc("signrawtransactionwithkey", unsigned, [BTC["public_vector_wif"]()], [], "ALL")
    check(signed["complete"], "Bitcoin control spend was not signed")
    spent = rpc("sendrawtransaction", signed["hex"])
    advanced = rpc("generatetodescriptor", 2, "raw(6a)")
    check(rpc("getblockhash", H + 2) == advanced[-1]
          and spent in rpc("getblock", advanced[0], 1)["tx"]
          and rpc("gettxout", txid, 0, False) is None, "Bitcoin spend did not confirm")
    unchanged()
    print("PASS Bitcoin spent H102:0 and reached H104, EQ21 ledger and both H103 spends unchanged")

    with BTC["core"](bin_dir) as other:
        BTC["replay"](other, raw)
        other("generatetodescriptor", 3, "raw(6a)")
        connect(rpc, other, H + 1, H + 3)
    check(rpc("getblockhash", H) == TIP and rpc("gettxout", txid, 0, False) is not None,
          "Bitcoin reorg failed to restore the inherited output")
    unchanged()
    check(archive(rpc, partial, "regtest", H, TIP, limit=1)["complete"],
          "Post-fork Bitcoin reorg prevented canonical import")
    print("PASS higher-work H103-H105 Bitcoin branch restored the outpoint, EQ21 unchanged")

    # Start another partial import to H101. Replace that stored tip and
    # H102 with a valid branch carrying a different H101 coinbase payout.
    resumed = root / "resumed.db"
    check(archive(rpc, resumed, "regtest", H, TIP, limit=H) == saved, "Partial archive differs")
    with BTC["core"](bin_dir) as other:
        for block in raw.splitlines()[1:H - 1]:
            check(other("submitblock", block.decode("ascii")) is None, "Common prefix rejected")
        reward = f"raw({BTC['SCRIPT']})"
        other("generatetodescriptor", 1, reward)
        check(other("sendrawtransaction", payment) == txid, "Wrong Bitcoin transfer")
        alternate, = other("generatetodescriptor", 1, reward)
        other("generatetodescriptor", 4, "raw(6a)")
        connect(rpc, other, H - 1, H + 4)
    check(rpc("getblockhash", H) == alternate != TIP and rpc("getblockhash", H - 1) != saved["tip"],
          "Historical prefix was not replaced")
    check(rpc("getblock", alternate, 1)["tx"][1:] == [txid], "Payment missing on alternate fork")
    alternate_state = rpc("gettxoutsetinfo", "muhash", H)
    check(alternate_state["bestblock"] == alternate and alternate_state["txouts"] == 4
          and BTC["sats"](alternate_state["total_amount"]) == original["amount"] + BTC["SUBSIDY"],
          "Replacement did not change inherited outputs")
    reject_resume(rpc, resumed, TIP, "Wrong fork anchor")
    reject_resume(rpc, resumed, alternate, "Archive targets a different fork")
    reject_resume(rpc, partial, TIP, "Wrong fork anchor")
    check(archive(rpc, root / "alternate.db", "regtest", H, alternate)["complete"],
          "Fresh alternate archive failed")
    print("PASS higher-work H101-H106 Bitcoin branch rejected on resume, archived separately")
    wrong = root / "alternate.hex"
    wrong.write_text("".join(rpc("getblock", rpc("getblockhash", h), 0) + "\n"
                             for h in range(H + 1)), encoding="ascii")
    node(binary, "init", root / "wrong", wrong, reject=True)
    unchanged()
    print(f"PASS EQ21 rejected valid Bitcoin prefix {alternate} with same transfer")
    print(f"PASS anchored EQ21 H{frozen['height']} remained {frozen['tip']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--bin", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="eq21-branches-") as directory:
        with BTC["core"](args.bin_dir) as rpc:
            exercise(Path(directory), args.bin, args.bin_dir, rpc)


if __name__ == "__main__":
    main()
