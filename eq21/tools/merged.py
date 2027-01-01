#!/usr/bin/env python3
"""Mine two EQ21 blocks with stock Zebra enforcing NU8 on a private test network."""

import argparse
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
LIVE = runpy.run_path(str(ROOT / "tools/live.py"))
check = LIVE["check"]
GENESIS = "05a60a92d99d85997cce3b87616c089f6124d7342af37106edc76126334a2c38"
HEADER = 1487


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RpcError(ValueError):
    pass


def rpc(api, method, *params):
    client = http.client.HTTPConnection("127.0.0.1", api, timeout=35)
    try:
        request = dict(jsonrpc="2.0", id=1, method=method, params=list(params))
        client.request("POST", "/", json.dumps(request), {"Content-Type": "application/json"})
        reply = json.loads(client.getresponse().read(1_000_000))
        if reply.get("error"):
            raise RpcError(str(reply["error"])[:300])
        return reply["result"]
    finally:
        client.close()


def until(predicate, seconds, label):
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except (RpcError, ConnectionError) as exc:
            last = exc
        time.sleep(.1)
    raise TimeoutError(f"{label} timed out. Last RPC error {last}")


@contextlib.contextmanager
def zebra(binary, path, listen, peer=None):
    path.mkdir()
    api = port()
    peers = [] if peer is None else [f"127.0.0.1:{peer}"]
    config = path / "zebra.toml"
    config.write_text(f"""
[network]
network = "Testnet"
listen_addr = "127.0.0.1:{listen}"
initial_mainnet_peers = []
initial_testnet_peers = {json.dumps(peers)}
cache_dir = false
peerset_initial_target_size = 1
max_connections_per_ip = 1

[network.testnet_parameters]
network_name = "EqParent"
network_magic = [233, 221, 33, 29]
target_difficulty_limit = "7fffff0000000000000000000000000000000000000000000000000000000000"
disable_pow = false
slow_start_interval = 0
funding_streams = []
lockbox_disbursements = []
checkpoints = false

[network.testnet_parameters.activation_heights]
"NU8" = 1

[state]
ephemeral = true

[rpc]
listen_addr = "127.0.0.1:{api}"
enable_cookie_auth = false

[mempool]
debug_enable_at_height = 0

[mining]
miner_address = "tmJymvcUCn1ctbghvTJpXBwHiMEB8P6wxNV"
extra_coinbase_data = "EQ21Parent"

[tracing]
filter = "info"
""")
    env = dict(os.environ, HOME=str(path), RAYON_NUM_THREADS="2", TOKIO_WORKER_THREADS="2")
    log = path / "zebra.log"
    with log.open("wb") as stream, subprocess.Popen(
            [binary, "-c", config, "start"], cwd=path, env=env,
            stdout=stream, stderr=stream, stdin=subprocess.DEVNULL) as proc:
        try:
            def ready():
                check(proc.poll() is None, f"{path.name} exited during startup")
                return rpc(api, "getinfo")
            until(ready, 30, "Zebra startup")
            yield api
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(5)


def block_hash(raw):
    return hashlib.sha256(hashlib.sha256(raw[:HEADER]).digest()).digest()[::-1].hex()


def at_tip(api, expected):
    return rpc(api, "getbestblockhash") == expected


def prepare(api, dest, height, prev, timestamp=None):
    # Wolf reserves a fixed auxiliary slot. The miner verifies the original
    # roots and replaces only that slot with the domain-separated EQ21 leaf.
    def fresh():
        t = rpc(api, "getblocktemplate", {"mode": "template",
                "wcashaux": {"blockhash": "11" * 32, "nonce": 0}})
        if t["height"] == height and t["previousblockhash"] == prev:
            return t
    t = until(fresh, 80 if height == 1 else 15, "fresh NU8 template")
    check(t["version"] == 4 and not t["transactions"], "expected one parent coinbase")
    check(t["defaultroots"]["merkleroot"] == t["coinbasetxn"]["hash"], "unexpected txid")
    stamp = t["curtime"] if timestamp is None else timestamp
    check(t["mintime"] <= stamp <= t["maxtime"], "parent time outside template range")
    job = dict(previous=prev, history=t["defaultroots"]["chainhistoryroot"],
               bits=t["bits"], time=stamp, coinbase=t["coinbasetxn"]["data"],
               txid=t["coinbasetxn"]["hash"], commitments=t["blockcommitmentshash"])
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(job))
    tmp.rename(dest)
    return stamp


def wait_for(path, processes):
    def published():
        for proc in processes:
            if proc.poll() not in (None, 0):
                raise ValueError(f"eq21d failed {proc.stderr.read(400)!r}")
        return path.is_file()
    until(published, 90, str(path.name))


def submit(validator, binary, node, data, prev, height, stamp, relay=None, audit=None):
    block = json.loads(data)
    work = bytes.fromhex(block["work"])
    check(work[:8] == b"EQ21ZEC1" and len(work) == 1691, "unexpected auxiliary proof")
    raw = work[40:]
    check(raw[4:36][::-1].hex() == prev, "stale parent header")
    check(int.from_bytes(raw[100:104], "little") == stamp, "timestamp mismatch")
    parent = block_hash(raw)
    # Force rejection by Equihash itself, not merely by the header target.
    bits = int.from_bytes(raw[104:108], "little")
    check(0x20008000 <= bits <= 0x207fffff, "unexpected local compact target")
    threshold = (bits & 0xffffff) << 232
    check(int(parent, 16) <= min(threshold, 0x3fffff << 232), "missed a target")
    bad = bytearray(raw)
    for index in range(143, HEADER):
        bad[index] ^= 1
        if int(block_hash(bad), 16) <= min(threshold, 0x3fffff << 232):
            break
        bad[index] ^= 1
    else:
        raise ValueError("no negative control available")
    check(rpc(validator, "submitblock", bad.hex()) == "rejected", "invalid solution accepted")
    check(at_tip(validator, prev), "invalid submission changed tip")
    # A third EQ21 data directory validates the same bad and good bytes
    # on successive restarts, without touching either live miner.
    def validate(content, valid):
        if audit is not None:
            return audit(height, content, valid)
        (node / f"{height}.json").write_bytes(content)
        return LIVE["sync"]["run"](binary, "merged-status", node, height=height if valid else None)

    block["work"] = (work[:40] + bad).hex()
    validate(json.dumps(block, separators=(",", ":")).encode(), False)
    print(f"PASS H{height} malformed solution below both targets rejected by stock Zebra and EQ21")
    state = validate(data, True)
    check(state["parent_tip"] == parent, "different parent on EQ21")
    print(f"PASS H{state['height']} replayed EQ21 block {state['tip']}")
    check(rpc(validator, "submitblock", raw.hex()) is None, "stock Zebra rejected solved block")
    nodes = [("validator", validator)]
    if relay:
        provider, seed = relay
        check(rpc(provider, "submitblock", raw.hex()) is None, "template node rejected solved block")
        nodes.extend([("provider", provider), ("peer", seed)])
    for label, api in nodes:
        until(lambda: at_tip(api, parent), 15, f"{label} parent tip")
        check(rpc(api, "getblock", parent, 0) == raw.hex(), f"{label} parent bytes differ")
    result = " and template node accepted, peer synced" if relay else " accepted"
    print(f"PASS H{height} stock Zebra{result}, "
          f"all readbacks byte-identical, nBits {bits:08x}, parent {parent}")
    return parent


def initialize(api):
    genesis = (ROOT.parent / "zebra-test/src/vectors/block-test-0-000-000.txt").read_text().strip()
    check(block_hash(bytes.fromhex(genesis)) == GENESIS, "unexpected genesis")
    check(rpc(api, "submitblock", genesis) is None, "genesis rejected")
    until(lambda: at_tip(api, GENESIS), 10, "genesis")


def catch_up(binary, source, replica):
    run = LIVE["sync"]["run"]
    expected = run(binary, "merged-status", source, height=2)
    with LIVE["child"](binary, "merged-serve", source) as server:
        address = LIVE["endpoint"](server, time.monotonic() + 30)

        def sync(height):
            return run(binary, "merged-sync", replica, address, height, height=height)

        first = sync(1)
        check(first["parent_tip"] == block_hash(
            bytes.fromhex(LIVE["sync"]["block"](source, 1)["work"])[40:]), "wrong first parent")
        check(run(binary, "merged-status", replica, height=1) == first, "failed restart")
        # The EQ21 block id without the parent binding is not a valid resume request.
        host, port_number = address.split(":")
        with socket.create_connection((host, int(port_number)), timeout=10) as conn:
            conn.sendall(b"EQ21LAB2" + bytes([1, 2]) + bytes.fromhex(first["tip"]))
            with conn.makefile("rb") as stream:
                check(stream.read(8) == b"MISMATCH", "peer accepted an unbound child tip")
        check(sync(2) == expected, "failed to resume at the withdrawal")
        check(sync(2) == expected, "repeat sync changed the ledger")
        check(run(binary, "merged-rollback", replica, 1, height=1) == first, "rollback failed")
        check(sync(2) == expected, "resync after rollback diverged")
        for name in ("1.json", "2.json"):
            check((source / name).read_bytes() == (replica / name).read_bytes(), "relay mismatch")
    print("PASS new EQ21 peer synced, restarted, rejected unbound tip, rolled back and resynced")


def replay(args, root):
    node = root / "replay"
    run = LIVE["sync"]["run"]
    state = run(args.bin, "merged-status", node, height=0)
    check(state["parent_tip"] == GENESIS, "wrong EQ21 parent genesis")
    with zebra(args.stock, root / "validator", port()) as validator:
        initialize(validator)
        prev = GENESIS
        for height in (1, 2):
            name = f"{height}.json"
            with (args.replay / name).open("rb") as f:
                data = f.read(32769)
            check(len(data) <= 32768, "oversized saved block")
            work = bytes.fromhex(json.loads(data)["work"])
            if height == 1:
                stamp = int.from_bytes(work[140:144], "little")
            else:
                stamp += 25
            prev = submit(validator, args.bin, node, data, prev, height, stamp)
        run(args.bin, "status", node, height=None)
        print("PASS synthetic profile rejected merged data directory")
    catch_up(args.bin, node, root / "replica")


def exercise(args, root):
    seed_port, provider_port = port(), port()
    with contextlib.ExitStack() as stack:
        # The submitblock validator has no peers. It cannot learn the winner
        # from the template node. The second stock node only gets it over P2P.
        start = stack.enter_context
        validator = start(zebra(args.stock, root / "validator", port()))
        seed = start(zebra(args.stock, root / "peer", seed_port))
        provider = start(zebra(args.template, root / "provider", provider_port, seed_port))
        for z in (validator, seed, provider):
            initialize(z)
        print("PASS three isolated Zebra nodes initialized, proof of work enabled")
        first_time = prepare(provider, root / "job1", 1, GENESIS)
        print("PASS NU8 V6 template received from peer-synced parent")
        a, b = root / "a", root / "b"
        audit = root / "audit"
        LIVE["sync"]["run"](args.bin, "merged-status", audit, height=0)
        deadline = time.monotonic() + 200
        sender = start(LIVE["child"](args.bin, "merged-claim", a, root / "job1"))
        address = LIVE["endpoint"](sender, deadline)
        receiver = start(LIVE["child"](args.bin, "merged-redeem", b, address, root / "job2"))
        prev = GENESIS
        for height in (1, 2):
            stamp = first_time + (height - 1) * 25
            if height == 2:
                prepare(provider, root / "job2", height, prev, stamp)
            path = (a if height == 1 else b) / f"{height}.json"
            wait_for(path, (sender, receiver))
            prev = submit(validator, args.bin, audit, path.read_bytes(), prev, height, stamp,
                          (provider, seed))
        left, log_a = LIVE["finish"](sender, "claimant", deadline)
        right, log_b = LIVE["finish"](receiver, "receiver", deadline)
        check(left == right and left["parent_tip"] == prev, "divergent EQ21 states")
        interval = LIVE["sync"]["publication_interval"](log_a + log_b)
        for d in (a, b):
            result = LIVE["sync"]["run"](args.bin, "merged-status", d, height=2)
            check(result == left, "node replay mismatch")
        for name in ("1.json", "2.json"):
            check((a / name).read_bytes() == (b / name).read_bytes(), "EQ21 bytes differ")
        print(f"PASS EQ21 claim, shield, withdrawal, replay, publication interval {interval/1000:.3f}s")
        print(json.dumps(left, sort_keys=True))
        catch_up(args.bin, a, root / "replica")
        if args.save:
            args.save.mkdir()
            for name in ("1.json", "2.json"):
                (args.save / name).write_bytes((a / name).read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    def resolved(s):
        return Path(s).resolve(strict=True)
    for key in ("stock", "bin"):
        parser.add_argument("--" + key, type=resolved, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--template", type=resolved, help="Wolf NU8 template binary for fresh mining")
    mode.add_argument("--replay", type=resolved, help="submit saved public blocks to fresh stock Zebra")
    parser.add_argument("--save", type=Path, help="new folder for the two public EQ21 blocks")
    args = parser.parse_args()
    check(not args.save or (args.template and not args.save.exists()), "save fresh runs to a new directory")
    os.environ.pop("EQ21_REGTEST_SNAPSHOT", None)
    with tempfile.TemporaryDirectory(prefix="eq21-merged-") as tmp:
        if args.replay:
            replay(args, Path(tmp))
        else:
            check(not args.stock.samefile(args.template), "expected two different builds")
            exercise(args, Path(tmp))


if __name__ == "__main__":
    main()
