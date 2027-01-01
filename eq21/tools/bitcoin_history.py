#!/usr/bin/env python3
"""Create and replay a Bitcoin Core regtest history through the EQ21 fork point."""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import runpy
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

REGTEST = runpy.run_path(str(Path(__file__).with_name("regtest.py")))
SCRIPT = REGTEST["SCRIPT"]
check = REGTEST["check"]
sats = REGTEST["sats"]
HEIGHT = 102
TIP = "27fe528ee6aa17b7206ad5ce73585f7cbcdbe4659b423d90db2657e10cdbf1e6"
AMOUNTS = (3_000_000_000, 1_999_990_000)
FEE = 10_000
SUBSIDY = 5_000_000_000
FIXTURE = Path(__file__).resolve().parents[1] / "lab/fixtures/bitcoin-history.hex"


@contextmanager
def core(bin_dir, *, with_endpoint=False):
    with tempfile.TemporaryDirectory(prefix="eq21-btc-") as directory:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        command = [
            bin_dir / "bitcoind", "-regtest", f"-datadir={directory}", "-disablewallet",
            "-nosettings", "-networkactive=0", "-listen=0", "-connect=0", "-dnsseed=0",
            "-fixedseeds=0", "-discover=0", "-listenonion=0", "-coinstatsindex",
            "-rpcbind=127.0.0.1", "-rpcallowip=127.0.0.1", f"-rpcport={port}",
            "-printtoconsole=0", "-mocktime=1700000000", "-assumevalid=0",
        ]
        cookie = Path(directory) / "regtest/.cookie"

        def rpc(method, *params):
            request = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params))
            auth = base64.b64encode(cookie.read_bytes().strip()).decode("ascii")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            try:
                conn.request("POST", "/", request, {"Authorization": "Basic " + auth,
                                                    "Content-Type": "application/json"})
                reply = conn.getresponse()
                check(reply.status == 200, f"HTTP {reply.status} during {method}")
                data = json.loads(reply.read(256_000), parse_float=Decimal)
                if data.get("error"):
                    raise ValueError(f"{method} failed with RPC code {data['error']['code']}")
                return data["result"]
            finally:
                conn.close()

        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as node:
            try:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    check(node.poll() is None, "Bitcoin Core exited at startup")
                    try:
                        info = rpc("getnetworkinfo")
                        break
                    except (ConnectionError, FileNotFoundError, ValueError):
                        time.sleep(.1)
                else:
                    raise TimeoutError("Bitcoin Core startup timed out")
                check(info["version"] == 320100 and not info["networkactive"]
                      and info["connections"] == 0, "Expected isolated Bitcoin Core 32.1")
                chain = rpc("getblockchaininfo")
                check(chain["chain"] == "regtest" and chain["blocks"] == 0,
                      "Expected new Bitcoin regtest chain")
                yield (rpc, directory, port) if with_endpoint else rpc
            finally:
                if node.poll() is None:
                    node.terminate()
                    try:
                        node.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        node.kill()
                        node.wait(timeout=5)
                        raise


def public_vector_wif():
    # Public test vector 1, same as the existing EQ21 regtest script.
    # This value goes only to the ephemeral walletless regtest RPC.
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    payload = b"\xef" + (1).to_bytes(32, "big") + b"\x01"
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    n = int.from_bytes(payload + checksum, "big")
    result = ""
    while n:
        n, index = divmod(n, 58)
        result = alphabet[index] + result
    return result


def generate(rpc):
    reward = f"raw({SCRIPT})"
    hashes = [rpc("getblockhash", 0)]
    hashes.extend(rpc("generatetodescriptor", 1, reward))
    hashes.extend(rpc("generatetodescriptor", HEIGHT - 2, "raw(6a)"))
    source = rpc("getblock", hashes[1], 1)["tx"][0]
    # Both outputs pay the same test script. Serialize them directly because
    # createrawtransaction expects distinct recipient addresses.
    unsigned = (b"\x02\0\0\0\x01" + bytes.fromhex(source)[::-1] + bytes(5)
                + b"\xff" * 4 + b"\x02")
    for amount in AMOUNTS:
        unsigned += amount.to_bytes(8, "little") + b"\x16" + bytes.fromhex(SCRIPT)
    unsigned += bytes(4)
    signed = rpc("signrawtransactionwithkey", unsigned.hex(), [public_vector_wif()], [], "ALL")
    check(signed["complete"], "Bitcoin regtest transaction signature missing")
    txid = rpc("sendrawtransaction", signed["hex"])
    hashes.extend(rpc("generatetodescriptor", 1, reward))
    check(rpc("getblock", hashes[-1], 1)["tx"][1:] == [txid], "Missing Bitcoin transfer")
    return "".join(rpc("getblock", h, 0) + "\n" for h in hashes).encode("ascii")


def inspect(rpc):
    chain = rpc("getblockchaininfo")
    check(chain["blocks"] == HEIGHT and chain["bestblockhash"] == TIP, "Wrong fork point")
    stats = rpc("gettxoutsetinfo", "muhash", HEIGHT)
    amount = sats(stats["total_amount"])
    check(stats["bestblock"] == TIP and stats["height"] == HEIGHT
          and stats["txouts"] == 3 and amount == 2 * SUBSIDY, "Wrong fork UTXO statistics")
    source = rpc("getblock", rpc("getblockhash", 1), 1)["tx"][0]
    check(rpc("gettxout", source, 0, False) is None, "Spent source still available")
    block = rpc("getblock", TIP, 2)
    reward, payment = block["tx"]
    check(len(payment["vin"]) == 1 and payment["vin"][0]["txid"] == source
          and payment["vin"][0]["vout"] == 0, "Broken Bitcoin ancestry")
    outputs = []
    for txid, vout, value, coinbase in [
        (payment["txid"], 0, AMOUNTS[0], False),
        (payment["txid"], 1, AMOUNTS[1], False),
        (reward["txid"], 0, SUBSIDY + FEE, True),
    ]:
        coin = rpc("gettxout", txid, vout, False)
        check(coin and coin["bestblock"] == TIP and coin["confirmations"] == 1
              and coin["coinbase"] is coinbase and coin["scriptPubKey"]["hex"] == SCRIPT
              and sats(coin["value"]) == value, "Unexpected inherited Bitcoin output")
        outputs.append(dict(txid=txid, vout=vout, amount=sats(coin["value"]),
                            coinbase=coin["coinbase"], script=coin["scriptPubKey"]["hex"]))
    return dict(height=HEIGHT, tip=TIP, time=block["time"], amount=amount,
                txid=payment["txid"], coinbase_txid=reward["txid"], source_txid=source,
                muhash=stats["muhash"], outputs=outputs)


def replay(rpc, raw):
    lines = raw.split(b"\n")
    check(len(lines) == HEIGHT + 2 and lines.pop() == b"", "Expected one hex block per line")
    genesis = rpc("getblockhash", 0)
    check(lines[0].decode("ascii") == rpc("getblock", genesis, 0), "Wrong Bitcoin genesis")
    for height, line in enumerate(lines[1:], 1):
        encoded = line.decode("ascii")
        check(0 < len(line) <= 2048 and bytes.fromhex(encoded).hex() == encoded,
              "Noncanonical Bitcoin block")
        check(rpc("submitblock", encoded) is None, f"Core rejected block {height}")
        actual = rpc("getblockhash", height)
        check(rpc("getblock", actual, 0) == encoded, f"Core readback differs at {height}")
    return inspect(rpc)


def check_probe(rpc, probe, original):
    # Compare identical non-witness bytes under EQ21 and Bitcoin signatures.
    # testmempoolaccept never broadcasts or adds either transaction to the mempool.
    check(0 < len(probe) <= 4096 and bytes.fromhex(probe).hex() == probe, "Invalid probe")
    decoded = rpc("decoderawtransaction", probe)
    inputs = decoded["vin"]
    check(len(inputs) == 1 and inputs[0].get("txid") == original["txid"]
          and inputs[0]["vout"] in (0, 1), "Probe must spend the inherited transfer")
    witness = inputs[0].get("txinwitness", [])
    check(len(witness) == 2 and witness[0].endswith("01") and len(witness[1]) == 66,
          "Expected a P2WPKH signature with SIGHASH_ALL")
    rejected, = rpc("testmempoolaccept", [probe])
    check(rejected["allowed"] is False and rejected["txid"] == decoded["txid"]
          and "Signature must be zero for failed CHECK(MULTI)SIG operation"
          in rejected.get("reject-reason", ""), "Expected Bitcoin signature rejection")
    control = rpc("signrawtransactionwithkey", probe, [public_vector_wif()], [], "ALL")
    check(control["complete"], "Failed to sign Bitcoin control")
    accepted, = rpc("testmempoolaccept", [control["hex"]])
    check(accepted["allowed"] and accepted["txid"] == rejected["txid"]
          and accepted["wtxid"] != rejected["wtxid"], "Bitcoin signature control failed")
    check(inspect(rpc) == original and rpc("getrawmempool") == [], "Bitcoin state changed")
    return dict(rejected, bitcoin_control_accepted=True)


def verify(bin_dir: Path, history: Path, probe: str | None = None) -> dict:
    """Compare fresh mining, a saved history, and full independent Core replay."""
    with history.open("rb") as stream:
        raw = stream.read(256_001)
    check(len(raw) <= 256_000, "Oversize regtest history")
    return compare(bin_dir, raw, probe)


def compare(bin_dir, raw, probe, create=None):
    with core(bin_dir) as producer:
        mined = generate(producer)
        expected = inspect(producer)
    if create is not None:
        raw = mined
    with core(bin_dir) as validator:
        observed = replay(validator, raw)
        check(expected == observed and mined == raw, "Regenerated history differs")
        if probe is not None:
            observed["probe"] = check_probe(validator, probe, observed)
    if create is not None:
        with create.open("xb") as stream:
            stream.write(mined)
    return observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--history", type=Path, default=FIXTURE, help="Raw Bitcoin history to verify")
    group.add_argument("--create", type=Path, help="Write regenerated public history to a new file")
    parser.add_argument("--probe", help="BTC serialization of a regtest EQ21 spend, in hex")
    args = parser.parse_args()
    if args.create is not None:
        result = compare(args.bin_dir, None, args.probe, args.create)
    else:
        result = verify(args.bin_dir, args.history, args.probe)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
