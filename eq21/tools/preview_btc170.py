#!/usr/bin/env python3
"""Reconstruct an early mainnet prefix for inspection. No import or fork activation."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import runpy
import sqlite3

archive = runpy.run_path(str(Path(__file__).with_name("archive.py")))
require = archive["require"]
ANCHOR = "00000000d1145790a8694403d4063f323d499e655c83426834d4ce2f8dd4a2ee"
GENESIS = "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f"


def inspect(db, rpc):
    info = rpc("getblockchaininfo")
    require(info["chain"] == "main" and not info["pruned"] and info["blocks"] >= 170
            and rpc("getblockhash", 0) == GENESIS and rpc("getblockhash", 170) == ANCHOR,
            "Need the pinned Bitcoin mainnet prefix")
    db.executescript(archive["SCHEMA"])
    tip = "00" * 32
    for h in range(171):
        tip = archive["append"](db, rpc, "main", h, tip)
    require(tip == rpc("getblockhash", 170) == ANCHOR, "Bitcoin prefix changed")
    transfer = db.execute("SELECT lower(hex(txid)) FROM tx WHERE height=170 AND pos=1").fetchone()[0]
    source = db.execute("SELECT lower(hex(txid)) FROM tx WHERE height=9 AND pos=0").fetchone()[0]
    outputs = []
    for index, sats in enumerate([1_000_000_000, 4_000_000_000]):
        require(archive["provenance"](db, transfer, 170, index) == [(9, source, 0, 5_000_000_000)],
                "Wrong previous output")
        row = db.execute("""
            SELECT o.sats FROM live l JOIN outputs o ON o.tx=l.tx AND o.n=l.vout
            WHERE l.txid=? AND l.vout=?""", (bytes.fromhex(transfer), index)).fetchone()
        require(row == (sats,), "Wrong output amount")
        outputs.append({"outpoint": f"{transfer}:{index}", "sats": sats})
    require(not db.execute("SELECT 1 FROM live WHERE txid=?", (bytes.fromhex(source),)).fetchone(),
            "Spent source still live")
    count, total, mature = db.execute("""
        SELECT count(*),sum(o.sats),sum(CASE WHEN t.coinbase=0 OR t.height+100<=171
            THEN o.sats ELSE 0 END) FROM live l JOIN tx t ON t.id=l.tx
        JOIN outputs o ON o.tx=l.tx AND o.n=l.vout""").fetchone()
    txs = db.execute("SELECT count(*) FROM tx").fetchone()[0]
    require((txs, count, total, mature) == (172, 171, 850_000_000_000, 355_000_000_000),
            "Historical UTXO totals differ")
    return dict(scope="historical preview only", height=170, anchor=tip, blocks=171,
                transactions=txs, live_outputs=count, live_sats=total,
                sats_past_coinbase_maturity_for_next_block=mature,
                source=f"{source}:0", source_height=9, outputs=outputs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datadir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8332)
    args = parser.parse_args()
    with closing(archive["LocalCore"](args.datadir, "main", args.port)) as core:
        with closing(sqlite3.connect(":memory:")) as scratch:
            print(json.dumps(inspect(scratch, core)))
