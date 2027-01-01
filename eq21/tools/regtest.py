#!/usr/bin/env python3
"""Reproduce a two-output snapshot on disposable, walletless Bitcoin Core 32.1."""

import argparse
from contextlib import closing, contextmanager
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile


H = 102
DEPTH = 100
SATOSHIS = 100_000_000
# Public SegWit test vector. Never send funds here.
SCRIPT = "0014751e76e8199196d454941c45d1b3a323f1433bd6"
CONVERTER_SHA256 = "532bb3ce8c84d1448b930b7f9195e97ce604da713c5d5e58c00ceff27490e9b9"


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sats(btc):
    value = btc * SATOSHIS  # JSON numbers are parsed as Decimal or int.
    check(value == int(value), "Fractional satoshi in Core response")
    return int(value)


@contextmanager
def regtest(bin_dir, data):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    shared = ["-regtest", f"-datadir={data}", f"-rpcport={port}"]
    daemon = [
        bin_dir / "bitcoind", *shared, "-disablewallet", "-nosettings",
        "-networkactive=0", "-listen=0", "-connect=0", "-dnsseed=0",
        "-fixedseeds=0", "-discover=0", "-listenonion=0", "-coinstatsindex",
        "-rpcbind=127.0.0.1", "-rpcallowip=127.0.0.1", "-printtoconsole=0",
        "-mocktime=1700000000",
    ]
    cli = [bin_dir / "bitcoin-cli", *shared, "-rpcconnect=127.0.0.1",
           "-rpcwait", "-rpcwaittimeout=10", "-rpcclienttimeout=20"]

    def rpc(method, *args):
        raw = subprocess.check_output([*cli, method, *map(str, args)], timeout=35, text=True)
        return raw.strip() if method == "getblockhash" else json.loads(raw, parse_float=Decimal)

    node = subprocess.Popen(daemon, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    try:
        network = rpc("getnetworkinfo")
        check(network["version"] == 320100, "Expected Bitcoin Core 32.1")
        check(not network["networkactive"] and network["connections"] == 0,
              "Expected an isolated node")
        chain = rpc("getblockchaininfo")
        check(chain["chain"] == "regtest" and chain["blocks"] == 0, "Expected fresh regtest")
        yield rpc
    finally:
        node.terminate()
        try:
            node.wait(timeout=15)
        except subprocess.TimeoutExpired:
            node.kill()
            node.wait()
            raise


def convert(converter, dump, db, rpc, block_hash):
    subprocess.run([sys.executable, "-I", "-B", converter, dump, db],
                   check=True, stdout=subprocess.DEVNULL, timeout=30)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM utxos ORDER BY txid, vout")]
    check(sorted(r["height"] for r in rows) == [1, H], "Unexpected reward heights")
    for row in rows:
        live = rpc("gettxout", row["txid"], row["vout"], "false")
        check(live and live["bestblock"] == block_hash
              and live["confirmations"] == H - row["height"] + 1
              and live["coinbase"] and row["coinbase"] == 1
              and live["scriptPubKey"]["hex"] == row["scriptpubkey"] == SCRIPT
              and sats(live["value"]) == row["value"] == 50 * SATOSHIS,
              "Converted coin disagrees with Core or the expected test rewards")
        row["coinbase"] = True
        parent = rpc("getblockhash", row["height"] - 1)
        row["prev_mtp"] = rpc("getblockheader", parent)["mediantime"]
    return rows


def capture(rpc, data, converter):
    reward = f"raw({SCRIPT})"
    rpc("generatetodescriptor", 1, reward)
    # OP_RETURN leaves no spendable outputs in the intervening blocks.
    rpc("generatetodescriptor", H - 2, "raw(6a)")
    rpc("generatetodescriptor", 1, reward)
    block_hash = rpc("getblockhash", H)
    dump = data / "utxo.dat"
    first = rpc("dumptxoutset", dump, "latest")
    stats = rpc("gettxoutsetinfo", "muhash", H)
    check(first["base_hash"] == stats["bestblock"] == block_hash
          and first["base_height"] == stats["height"] == H, "Wrong snapshot block")
    rows = convert(converter, dump, data / "utxo.sqlite", rpc, block_hash)
    total = sum(r["value"] for r in rows)
    check(len(rows) == first["coins_written"] == stats["txouts"]
          and total == sats(stats["total_amount"]), "Wrong UTXO count or satoshi total")

    rpc("generatetodescriptor", DEPTH, "raw(6a)")
    tip = rpc("getblockchaininfo")
    check(tip["blocks"] == H + DEPTH and rpc("getblockhash", H) == block_hash
          and rpc("getblockheader", block_hash)["confirmations"] == DEPTH + 1,
          "Snapshot block missing from the confirmed chain")
    later = data / "historical.dat"
    second = rpc("dumptxoutset", later, "rollback", json.dumps({"rollback": H}))
    check(second["base_hash"] == block_hash and second["base_height"] == H
          and second["txoutset_hash"] == first["txoutset_hash"]
          and later.read_bytes() == dump.read_bytes(), "Historical recapture differs")
    snapshot = dict(network="regtest", height=H, block_hash=block_hash,
                    confirmed_height=tip["blocks"], confirmed_hash=tip["bestblockhash"],
                    confirmed_mtp=tip["mediantime"], total_sats=total, count=len(rows), utxos=rows)
    audit = dict(bitcoin_core="32.1", network="regtest", snapshot_height=H,
                 snapshot_hash=block_hash, confirmed_height=tip["blocks"],
                 confirmed_hash=tip["bestblockhash"], depth=DEPTH,
                 txoutset_hash=first["txoutset_hash"], muhash=stats["muhash"],
                 core_count=stats["txouts"], core_total_sats=sats(stats["total_amount"]),
                 converter_sha256=CONVERTER_SHA256, recaptured_identically=True)
    return snapshot, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--converter", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="New directory to create")
    args = parser.parse_args()
    source = args.converter.read_bytes()
    check(hashlib.sha256(source).hexdigest() == CONVERTER_SHA256,
          "Expected Bitcoin Core 32.1 contrib/utxo-tools/utxo_to_sqlite.py")
    args.out.mkdir(mode=0o700, exist_ok=False)
    with tempfile.TemporaryDirectory(dir=args.out) as scratch:
        data = Path(scratch).resolve()
        # Run exactly the verified bytes, even if the source path changes.
        converter = data / "utxo_to_sqlite.py"
        with converter.open("xb") as copy:
            copy.write(source)
        with regtest(args.bin_dir.resolve(strict=True), data) as rpc:
            snapshot, audit = capture(rpc, data, converter)
    for name, result in (("audit.json", audit), ("snapshot.json", snapshot)):
        with (args.out / name).open("x", encoding="utf-8") as out:
            json.dump(result, out, indent=2, sort_keys=True)
            out.write("\n")
    print(json.dumps(audit, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
