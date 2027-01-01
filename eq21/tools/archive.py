#!/usr/bin/env python3
"""Build a local Bitcoin archive from a trusted, already validated Core node.

This optional lookup database is never consensus input. Keep the same end height
and anchor on resume. A reorganization requires a different, freshly built file.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from contextlib import closing
from decimal import Decimal


SCHEMA = """
BEGIN;
CREATE TABLE target(chain TEXT, height INTEGER, anchor TEXT);
CREATE TABLE blocks(height INTEGER PRIMARY KEY, hash TEXT UNIQUE, raw BLOB NOT NULL);
CREATE TABLE tx(id INTEGER PRIMARY KEY, height INTEGER, pos INTEGER, txid BLOB,
                coinbase INTEGER, offset INTEGER, size INTEGER, UNIQUE(height,pos));
CREATE INDEX occurrences ON tx(txid);
CREATE TABLE outputs(tx INTEGER, n INTEGER, sats INTEGER, script BLOB,
                     excluded INTEGER, PRIMARY KEY(tx,n)) WITHOUT ROWID;
CREATE INDEX scripts ON outputs(script);
CREATE TABLE inputs(tx INTEGER, n INTEGER, source INTEGER, vout INTEGER,
                    PRIMARY KEY(tx,n)) WITHOUT ROWID;
CREATE UNIQUE INDEX spends ON inputs(source,vout);
CREATE TABLE live(txid BLOB, vout INTEGER, tx INTEGER,
                  PRIMARY KEY(txid,vout)) WITHOUT ROWID;
PRAGMA user_version=1;
"""


def require(ok, message):
    if not ok:
        raise ValueError(message)


def check_target(rpc, chain, height, anchor):
    info = rpc("getblockchaininfo")
    require(info["chain"] == chain and info["pruned"] is False
            and info["initialblockdownload"] is False
            and info["headers"] == info["blocks"] >= height, "Need a synced archival node")
    states = rpc("getchainstates")["chainstates"]
    require(len(states) == 1 and states[0]["validated"] is True
            and "snapshot_blockhash" not in states[0]
            and states[0]["bestblockhash"] == info["bestblockhash"],
            "Expected one fully validated, non-snapshot chainstate")
    require(rpc("getblockhash", height) == anchor, "Wrong fork anchor")


def compact_size(n):
    if n < 253:
        return bytes([n])
    if n <= 65535:
        return b"\xfd" + n.to_bytes(2, "little")
    return b"\xfe" + n.to_bytes(4, "little")


def append(db, rpc, chain, h, previous):
    block_hash = rpc("getblockhash", h)
    block = rpc("getblock", block_hash, 2)
    raw = bytes.fromhex(rpc("getblock", block_hash, 0))
    require(len(raw) >= 81 and block["height"] == h and block["hash"] == block_hash
            and hashlib.sha256(hashlib.sha256(raw[:80]).digest()).digest()[::-1].hex()
            == block_hash and raw[4:36][::-1].hex() == previous,
            f"Disconnected Bitcoin header at {h}")
    count = compact_size(len(block["tx"]))
    offset = 80 + len(count)
    require(raw[80:offset] == count and block["tx"], "Transaction count mismatch")
    db.execute("INSERT INTO blocks VALUES(?,?,?)", (h, block_hash, raw))
    for pos, tx in enumerate(block["tx"]):
        encoded = bytes.fromhex(tx["hex"])
        require(encoded and raw.startswith(encoded, offset), "Transaction bytes differ")
        txid = bytes.fromhex(tx["txid"])
        coinbase = "coinbase" in tx["vin"][0]
        require(coinbase == (pos == 0), "Unexpected coinbase")
        row = db.execute("INSERT INTO tx(height,pos,txid,coinbase,offset,size) VALUES(?,?,?,?,?,?)",
                         (h, pos, txid, coinbase, offset, len(encoded))).lastrowid
        offset += len(encoded)
        if not coinbase:
            for n, vin in enumerate(tx["vin"]):
                key = (bytes.fromhex(vin["txid"]), vin["vout"])
                source = db.execute("SELECT tx FROM live WHERE txid=? AND vout=?", key).fetchone()
                require(source is not None, "Missing or spent Bitcoin output")
                db.execute("INSERT INTO inputs VALUES(?,?,?,?)", (row, n, source[0], key[1]))
                db.execute("DELETE FROM live WHERE txid=? AND vout=?", key)
        for n, output in enumerate(tx["vout"]):
            value = output["value"]
            require(isinstance(value, (int, Decimal)), "Expected exact BTC amount")
            sats = value * 100_000_000
            require(output["n"] == n and sats == int(sats) and 0 <= sats <= 2_100_000_000_000_000,
                    "Invalid Bitcoin output")
            script = bytes.fromhex(output["scriptPubKey"]["hex"])
            excluded = h == 0 or script.startswith(b"\x6a") or len(script) > 10_000
            db.execute("INSERT INTO outputs VALUES(?,?,?,?,?)", (row, n, int(sats), script, excluded))
            if not excluded:
                # The two historical mainnet BIP30 exceptions supersede the
                # earlier live coin but leave both transaction occurrences.
                if chain == "main" and h in (91842, 91880) and coinbase:
                    db.execute("DELETE FROM live WHERE txid=? AND vout=?", (txid, n))
                db.execute("INSERT INTO live VALUES(?,?,?)", (txid, n, row))
    require(offset == len(raw), "Trailing block data")
    return block_hash


def archive(rpc, path, chain, height, anchor, limit=None):
    require(chain in ("main", "regtest") and 0 <= height < 2**31
            and (limit is None or limit > 0), "Invalid chain or range")
    require(len(anchor) == 64 and bytes.fromhex(anchor).hex() == anchor, "Invalid anchor")
    check_target(rpc, chain, height, anchor)
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            with db:
                db.executescript(SCHEMA)
                db.execute("INSERT INTO target VALUES(?,?,?)", (chain, height, anchor))
        require(db.execute("PRAGMA user_version").fetchone() == (1,)
                and db.execute("SELECT * FROM target").fetchall() == [(chain, height, anchor)],
                "Archive targets a different fork")
        last = db.execute("SELECT height,hash FROM blocks ORDER BY height DESC LIMIT 1").fetchone()
        start, previous = (last[0] + 1, last[1]) if last else (0, "00" * 32)
        require(start <= height + 1 and (not last or rpc("getblockhash", start - 1) == previous),
                "Archived tip no longer active")
        end = height + 1 if limit is None else min(height + 1, start + limit)
        for first in range(start, end, 100):
            with db:
                stop = min(first + 100, end)
                for h in range(first, stop):
                    previous = append(db, rpc, chain, h, previous)
                require(rpc("getblockhash", stop - 1) == previous and
                        rpc("getblockhash", height) == anchor, "Chain changed during import")
        return dict(height=end - 1, tip=previous, added=end - start, complete=end == height + 1)


def provenance(db, txid, height, n):
    """Immediate public parents of the transaction creating a particular output."""
    return db.execute("""
        SELECT p.height, lower(hex(p.txid)), i.vout, o.sats
        FROM tx t JOIN outputs co ON co.tx=t.id JOIN inputs i ON i.tx=t.id
        JOIN tx p ON p.id=i.source JOIN outputs o ON o.tx=p.id AND o.n=i.vout
        WHERE t.txid=? AND t.height=? AND co.n=? ORDER BY i.n
    """, (bytes.fromhex(txid), height, n)).fetchall()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bitcoin-cli", type=Path, required=True)
    parser.add_argument("--datadir", type=Path, required=True)
    parser.add_argument("--chain", choices=("main", "regtest"), required=True)
    parser.add_argument("--rpcport", type=int)
    parser.add_argument("--height", type=int, required=True)
    parser.add_argument("--anchor", required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    port = args.rpcport if args.rpcport is not None else (8332 if args.chain == "main" else 18443)
    require(1 <= port <= 65535, "Invalid RPC port")
    cli = [args.bitcoin_cli.resolve(strict=True), f"-datadir={args.datadir.resolve(strict=True)}",
           f"-chain={args.chain}", f"-conf={os.devnull}", "-rpcconnect=127.0.0.1",
           f"-rpcport={port}", "-rpcclienttimeout=60"]

    def read(method, *params):
        require(method in ("getblock", "getblockhash", "getblockchaininfo", "getchainstates"),
                "Archive RPC must be read-only")
        raw = subprocess.check_output([*cli, method, *map(str, params)], timeout=65, text=True)
        if method == "getblockhash" or (method == "getblock" and params[-1] == 0):
            return raw.strip()
        return json.loads(raw, parse_float=Decimal)

    print(json.dumps(archive(read, args.db, args.chain, args.height, args.anchor, args.limit)))


if __name__ == "__main__":
    main()
