#!/usr/bin/env python3
"""Compare a closed archive and default Core SQLite conversion against a v2 dump.

Both SQLite files must be offline and checkpointed. An index on utxos(txid,vout)
speeds the second pass. Without one SQLite can use substantial temporary disk.
This audit neither supplies consensus state nor authenticates the supplied tip.
"""

import argparse
from contextlib import closing, contextmanager
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import runpy
import sqlite3
import struct
import sys

PIN = runpy.run_path(str(Path(__file__).with_name("regtest.py")))["CONVERTER_SHA256"]
NETWORK = {"main": bytes.fromhex("f9beb4d9"), "regtest": bytes.fromhex("fabfb5da")}
CAP = 21_000_000 * 100_000_000
CORE = "SELECT txid,vout,value,coinbase,height,scriptpubkey FROM utxos"
# A broken reference must fail validation instead of disappearing in an inner join.
LIVE = """
    SELECT l.txid,l.vout,o.sats,t.coinbase,t.height,o.script
    FROM live l
    LEFT JOIN tx t ON t.id=l.tx AND t.txid=l.txid
    LEFT JOIN outputs o ON o.tx=l.tx AND o.n=l.vout AND o.excluded=0
    ORDER BY l.txid,l.vout
"""


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verified_source(path):
    with Path(path).open("rb") as source:
        data = source.read(1_000_001)
    require(hashlib.sha256(data).hexdigest() == PIN, "Unexpected Core converter hash")
    return data


@contextmanager
def readonly(path):
    path = Path(path).resolve(strict=True)

    def identity():
        require(not any(Path(str(path) + ext).exists() for ext in ("-wal", "-shm", "-journal")),
                "Close and checkpoint the SQLite inputs first")
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    before = identity()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA cache_size=-8192")
        require(hasattr(db, "setlimit"), "Use Python 3.11+ for bounded SQLite record lengths")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8_000_000)
        yield db
    require(before == identity(), "SQLite input changed during reconciliation")


class Reader:
    """Bound the trusted converter's variable-length reads and detect short EOF."""

    def __init__(self, file):
        self.file = file
        self.remaining = 0

    def read(self, size):
        self.remaining -= 1
        require(self.remaining >= 0 and 0 <= size <= 10_000, "Malformed dump record")
        data = self.file.read(size)
        require(len(data) == size, "Truncated dump record")
        return data


def conversion(core, source, dump, chain, tip):
    # Execute only the pinned bytes, never re-open the supplied converter.
    decoder = {"__name__": "core_converter"}
    exec(compile(source, "verified_utxo_to_sqlite.py", "exec", optimize=0), decoder)
    compact = decoder["read_compactsize"]
    varint = decoder["read_varint"]
    amount = decoder["decompress_amount"]
    script = decoder["decompress_script"]
    path = Path(dump)
    before = path.stat()
    with path.open("rb") as file:
        header = file.read(51)
        require(len(header) == 51 and header[:7] == b"utxo\xff\x02\x00",
                "Expected Bitcoin Core v2 dump")
        require(header[7:11] == NETWORK[chain] and header[11:43][::-1].hex() == tip,
                "Dump network or anchor mismatch")
        count = int.from_bytes(header[43:], "little")
        reader = Reader(file)
        left = 0
        seen = 0
        for row in core.execute(CORE + " ORDER BY rowid"):
            require(seen < count, "Extra converted row")
            reader.remaining = 64
            if left == 0:
                txid = reader.read(32)[::-1].hex()
                left = compact(reader)
                require(0 < left <= count - seen, "Invalid dump group size")
            index, code = compact(reader), varint(reader)
            expected = (txid, index, amount(varint(reader)), code & 1,
                        code >> 1, script(reader).hex())
            require(row == expected, f"Conversion differs from dump at row {seen + 1}")
            left -= 1
            seen += 1
        require(seen == count and not file.read(1), "Dump length or converted count mismatch")
        after = path.stat()
        require(before.st_mtime_ns == after.st_mtime_ns and before.st_size == after.st_size
                and before.st_ino == after.st_ino, "Core dump changed during audit")
        return count


def coin(row, height, text):
    txid, index, sats, coinbase, created, script = row
    if text:
        require(type(txid) is str and type(script) is str, "Use default hex conversion")
        txid, script = bytes.fromhex(txid), bytes.fromhex(script)
    require(type(txid) is bytes and len(txid) == 32 and type(script) is bytes
            and len(script) <= 10_000 and not script.startswith(b"\x6a"),
            "Malformed outpoint, script or archive reference")
    require(all(type(value) is int for value in (index, sats, coinbase, created))
            and 0 <= index < 0xffffffff and 0 <= sats <= CAP
            and coinbase in (0, 1) and 1 <= created <= height, "Invalid integer field")
    return txid, index, sats, coinbase, created, script


def script_type(script):
    """Classify the locking template only. Do not infer ownership or spendability."""
    if len(script) == 22 and script[:2] == b"\x00\x14":
        return "p2wpkh"
    if len(script) == 34:
        if script[:2] == b"\x00\x20":
            return "p2wsh"
        if script[:2] == b"\x51\x20":
            return "p2tr"
    if len(script) == 25 and script[:3] == b"\x76\xa9\x14" and script[-2:] == b"\x88\xac":
        return "p2pkh"
    if len(script) == 23 and script[:2] == b"\xa9\x14" and script[-1] == 0x87:
        return "p2sh"
    if (len(script) in (35, 67) and script[0] == len(script) - 2 and script[-1] == 0xac
            and (script[1] in (2, 3) if len(script) == 35 else script[1] == 4)):
        return "p2pk"
    return "other"


def reconcile(archive, core_db, dump, converter, height, tip):
    require(type(height) is int and 0 <= height < 2**31 and len(tip) == 64
            and bytes.fromhex(tip).hex() == tip, "Invalid height or tip")
    source = verified_source(converter)
    with readonly(archive) as db, readonly(core_db) as core:
        require(db.execute("PRAGMA user_version").fetchone() == (1,), "Unknown archive format")
        target = db.execute("SELECT chain,height,anchor FROM target LIMIT 2").fetchall()
        require(len(target) == 1 and target[0][0] in NETWORK and target[0][1:] == (height, tip),
                "Archive target mismatch")
        chain = target[0][0]
        require(db.execute("SELECT height,hash FROM blocks ORDER BY height DESC LIMIT 1").fetchone()
                == (height, tip), "Incomplete or inconsistent archive")
        count = conversion(core, source, dump, chain, tip)
        # Display-order hashes and little-endian integers, sorted by txid then
        # numeric vout. This audit digest is distinct from Core's MuHash.
        digest = hashlib.sha256(b"EQ21/archive/utxos/v1\0" + NETWORK[chain]
                                + struct.pack("<I", height) + bytes.fromhex(tip)
                                + struct.pack("<Q", count))
        previous = None
        seen = total = 0
        templates = {}
        ordered = core.execute(CORE + " ORDER BY txid COLLATE BINARY,vout")
        for indexed, converted in zip_longest(db.execute(LIVE), ordered):
            require(indexed is not None and converted is not None, "Missing or extra live output")
            item = coin(indexed, height, False)
            require(item == coin(converted, height, True), f"UTXO mismatch at sorted row {seen + 1}")
            require(previous is None or previous < item[:2], "Duplicate or unordered outpoint")
            previous = item[:2]
            txid, vout, sats, coinbase, created, script = item
            digest.update(txid + struct.pack("<IQBIH", vout, sats, coinbase, created, len(script))
                          + script)
            group = templates.setdefault(script_type(script), {
                "count": 0, "sats": 0, "immature_coinbase_count": 0, "immature_coinbase_sats": 0})
            group["count"] += 1
            group["sats"] += sats
            if coinbase and height + 1 - created < 100:
                group["immature_coinbase_count"] += 1
                group["immature_coinbase_sats"] += sats
            total += sats
            seen += 1
        require(seen == count and total <= CAP, "Unexpected count or supply")
        return dict(chain=chain, height=height, tip=tip, count=count, total_sats=total,
                    sha256=digest.hexdigest(), templates=templates)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("archive", "core-db", "dump", "converter"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--height", type=int, required=True)
    parser.add_argument("--tip", required=True)
    print(json.dumps(reconcile(**vars(parser.parse_args())), sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (OSError, sqlite3.Error, ValueError, AssertionError) as error:
        sys.exit(f"Reconciliation failed: {error}")
