#!/usr/bin/env python3
"""Exercise archive indexing on one fresh isolated Bitcoin Core regtest."""

import argparse
import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path
import runpy
import sqlite3
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    args = parser.parse_args()
    history = runpy.run_path(str(Path(__file__).with_name("bitcoin_history.py")))
    module = runpy.run_path(str(Path(__file__).with_name("archive.py")))
    archive, check = module["archive"], module["require"]
    with tempfile.TemporaryDirectory(prefix="eq21-index-") as directory, history["core"](args.bin_dir, with_endpoint=True) as endpoint:
        rpc, datadir, port = endpoint
        path = Path(directory) / "archive.db"
        raw = history["generate"](rpc)
        result = history["inspect"](rpc)
        h, tip = result["height"], result["tip"]
        # Exercise the actual bitcoin-cli transport before switching to direct
        # RPC for the rest of the test, including simulated interruption.
        argv = [sys.executable, "-IB", Path(__file__).with_name("archive.py"),
                "--bitcoin-cli", args.bin_dir / "bitcoin-cli", "--datadir", datadir,
                "--rpcport", str(port), "--chain", "regtest", "--height", str(h),
                "--anchor", tip, "--db", path, "--limit", "3"]
        initial = json.loads(subprocess.check_output(argv, timeout=90))
        check(initial["height"] == 2 and initial["added"] == 3, "CLI import failed")
        print("PASS read-only bitcoin-cli archive transport on isolated regtest")
        first = archive(rpc, path, "regtest", h, tip, limit=48)
        check(first["height"] == 50 and first["added"] == 48 and not first["complete"],
              "Partial import failed")
        for height, anchor in [(h, "00" * 32), (h - 1, rpc("getblockhash", h - 1))]:
            try:
                archive(rpc, path, "regtest", height, anchor)
            except ValueError as error:
                check("anchor" in str(error) or "different fork" in str(error), "Wrong rejection")
            else:
                raise ValueError("Accepted conflicting target")
        print("PASS wrong anchor and conflicting resume rejected")

        def interrupted(method, *params):
            if method == "getblockhash" and params == (80,):
                raise InterruptedError("Simulated interruption")
            return rpc(method, *params)

        try:
            archive(interrupted, path, "regtest", h, tip)
        except InterruptedError:
            pass
        final = archive(rpc, path, "regtest", h, tip)
        check(final == dict(height=h, tip=tip, added=52, complete=True), "Resume failed")
        check(archive(rpc, path, "regtest", h, tip)["added"] == 0, "Repeat failed")
        print("PASS interrupted batch rolled back, import resumed, second run added nothing")
        with closing(sqlite3.connect(path)) as db:
            blocks = db.execute("SELECT raw FROM blocks ORDER BY height")
            check(b"".join(r[0].hex().encode() + b"\n" for r in blocks) == raw, "Archive bytes differ")
            ancestry = module["provenance"](db, result["txid"], h, 1)
            check(ancestry == [(1, result["source_txid"], 0, 5_000_000_000)], "Wrong parent")
            coins = db.execute("""
                SELECT lower(hex(l.txid)),l.vout,o.sats,lower(hex(o.script)),t.coinbase
                FROM live l JOIN tx t ON t.id=l.tx JOIN outputs o ON o.tx=l.tx AND o.n=l.vout
            """)
            expected = [(o["txid"], o["vout"], o["amount"], o["script"], o["coinbase"])
                        for o in result["outputs"]]
            check(sorted(coins) == sorted(expected), "UTXOs differ from Core")
            print("PASS 103 raw blocks, three UTXOs match Core, H102 output traces to H1")


if __name__ == "__main__":
    main()
