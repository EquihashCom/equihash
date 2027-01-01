#!/usr/bin/env python3
"""Test read-only UTXO reconciliation with two disposable Bitcoin Core nodes."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--converter", type=Path, required=True)
    args = parser.parse_args()
    tool = Path(__file__).with_name("reconcile.py")
    audit = runpy.run_path(str(tool))
    history = runpy.run_path(str(tool.with_name("bitcoin_history.py")))
    archive = runpy.run_path(str(tool.with_name("archive.py")))["archive"]
    check = audit["require"]
    with tempfile.TemporaryDirectory(prefix="eq21-reconcile-") as root:
        root = Path(root).resolve()
        index, core, dump = root / "archive.db", root / "coins.db", root / "coins.dat"
        with history["core"](args.bin_dir) as rpc:
            raw = history["generate"](rpc)
            point = history["inspect"](rpc)
            h, tip = point["height"], point["tip"]
            archive(rpc, index, "regtest", h, tip)
        with history["core"](args.bin_dir) as rpc:
            check(history["replay"](rpc, raw) == point, "Core instances disagree")
            meta = rpc("dumptxoutset", str(dump), "latest")
            check(meta["base_height"] == h and meta["base_hash"] == tip, "Wrong Core dump")

        # Execute the checked bytes isolated, without reopening a mutable source file.
        subprocess.run([sys.executable, "-IB", "-", dump, core], timeout=30, check=True,
                       input=audit["verified_source"](args.converter), stdout=subprocess.DEVNULL)
        paths = dict(archive=index, core_db=core, dump=dump, converter=args.converter)
        call = [sys.executable, "-IB", tool, "--archive", index, "--core-db", core,
                "--dump", dump, "--converter", args.converter, "--height", str(h), "--tip", tip]
        before = [path.read_bytes() for path in (index, core, dump)]
        result = json.loads(subprocess.check_output(call, timeout=30))
        check(result["count"] == meta["coins_written"] == 3
              and result["total_sats"] == point["amount"], "Mismatch against Bitcoin Core")
        check(result["sha256"] == "03006a095ba7a52b7f7f657180a35632c62df3ec1b0109a8e6f1710fe9377aa7",
              "Regtest audit digest changed")
        check(before == [path.read_bytes() for path in (index, core, dump)], "Input bytes changed")
        check(result["templates"] == {"p2wpkh": {"count": 3, "sats": 10_000_000_000,
              "immature_coinbase_count": 1, "immature_coinbase_sats": 5_000_010_000}},
              "Script or maturity totals differ")
        for name, script in [("p2pkh", "76a914" + "aa"*20 + "88ac"),
                             ("p2sh", "a914" + "bb"*20 + "87"),
                             ("p2pk", "2102" + "cc"*32 + "ac"),
                             ("p2pk", "4104" + "cc"*64 + "ac"),
                             ("p2tr", "5120" + "11"*32),
                             ("p2wsh", "0020" + "22"*32),
                             ("other", "0014" + "ff"*19), ("other", "51"), ("other", "")]:
            check(audit["script_type"](bytes.fromhex(script)) == name, "Script type mismatch")
        print("PASS", json.dumps(result, sort_keys=True))

        def reject(name, **override):
            try:
                audit["reconcile"](**(dict(paths, height=h, tip=tip) | override))
            except ValueError:
                return
            raise ValueError(f"Accepted {name}")

        reject("wrong height", height=h - 1)
        reject("wrong tip", tip="00" * 32)
        for label, filename, sql in [
            ("offsetting values", "archive", """UPDATE outputs SET sats=sats+
                CASE n WHEN 0 THEN 1 ELSE -1 END WHERE tx IN (SELECT id FROM tx WHERE coinbase=0)"""),
            ("incorrect height", "archive", "UPDATE tx SET height=height-1 WHERE coinbase=0"),
            ("incorrect script", "archive", "UPDATE outputs SET script=x'51'"),
            ("incorrect coinbase", "archive", "UPDATE tx SET coinbase=0"),
            ("fractional value", "archive", "UPDATE outputs SET sats=sats+0.5"),
            ("missing live coin", "archive", "DELETE FROM live WHERE vout=1"),
            ("extra live coin", "archive", "INSERT INTO live VALUES(zeroblob(32),3,1)"),
            ("wrong vout", "archive", "UPDATE live SET vout=9 WHERE vout=1"),
            ("dangling reference", "archive", "UPDATE live SET tx=999999 WHERE vout=1"),
            ("changed converted value", "core_db", "UPDATE utxos SET value=value-1"),
            ("duplicate converted row", "core_db", "INSERT INTO utxos SELECT * FROM utxos LIMIT 1"),
            ("missing conversion", "core_db", "DELETE FROM utxos WHERE vout=1"),
        ]:
            copy = root / (label + ".db")
            shutil.copyfile(paths[filename], copy)
            with closing(sqlite3.connect(copy)) as db, db:
                check(db.execute(sql).rowcount > 0, "Mutation had no effect")
            reject(label, **{filename: copy})

        # A matching error in both databases must still fail against the raw dump.
        paired = root / "both.db"
        shutil.copyfile(core, paired)
        with closing(sqlite3.connect(paired)) as db, db:
            db.execute("UPDATE utxos SET value=value+CASE vout WHEN 0 THEN 1 ELSE -1 END WHERE coinbase=0")
        reject("both databases changed", archive=root / "offsetting values.db", core_db=paired)
        original = dump.read_bytes()
        altered = root / "altered.dat"
        for offset in (0, 5, 7, 11, 43):
            bad = bytearray(original)
            bad[offset] ^= 1
            altered.write_bytes(bad)
            reject("corrupt dump header", dump=altered)
        for bad in (original[:-1], original + b"\x00"):
            altered.write_bytes(bad)
            reject("wrong dump length", dump=altered)
        reject("wrong converter", converter=tool)
        with closing(sqlite3.connect(core)) as db, db:
            db.execute("CREATE INDEX coins ON utxos(txid,vout)")
        check(audit["reconcile"](**paths, height=h, tip=tip) == result,
              "Indexed rerun produced a different digest")
        print("PASS offsetting values and other mismatches rejected, indexed digest unchanged")


if __name__ == "__main__":
    main()
