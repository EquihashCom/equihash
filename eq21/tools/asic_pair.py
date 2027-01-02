#!/usr/bin/env python3
"""Run the two-block private EQ21 fork with external ZIP-301 work. No solver."""
import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shutil
import socket
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
VECTORS = HERE.parent / "lab/fixtures"
ZEC = runpy.run_path(str(HERE / "merged.py"))
rpc = ZEC["rpc"]
check = ZEC["check"]
HEADER = ZEC["HEADER"]
WORK_OFFSET = 40
WORK_SIZE = 1691
# Restrict this bridge to the reviewed, fixed Bitcoin regtest fork and NU8 coinbases.
PINS = {
    103: "157fce7cd985f23797ec7460531805742b10fa158dabd86a4df1ddb27bd8e2e7",
    104: "ad58bc6bef807e5dadf6ce70e0dfb393d293691c67f6c042b3cdeac612ec0103",
}
SCOPE = "private-NU8-BTC-regtest"
WORKER = "eq21.z15"
SLOT = 25
SHARE = ((1 << 256) - 1) // (420_000 * SLOT)
CHILD = 0x3fffff << 232
MAX_LINE = 4096


def fixture(height):
    data = (VECTORS / f"fork/{height}.json").read_bytes()
    check(hashlib.sha256(data).hexdigest() == PINS[height], "unexpected fork vector")
    return json.loads(data)


def blake(person, data):
    return hashlib.blake2b(data, digest_size=32, person=person).digest()


def history(first):
    """One NU8 V3 history leaf only. Both private parent blocks are coinbase-only."""
    # Empty roots in wire order. Zebra getblock returns Sapling reversed, Orchard raw.
    sapling = bytes.fromhex("3e49b5f954aa9d3545bc6c37744661eea48d7c34e3000d82b7f0010c30f4c2fb")[::-1]
    orchard = bytes.fromhex("ae2935f1dfd8a24aed7c70df7de3a668eb7a49b1319880dde2bbd9031ae5d82f")
    check(len(first) == 1651 and first[104:108] == bytes.fromhex("1d856b20"), "wrong parent bits")
    work = (1 << 256) // ((0x6b851d << 232) + 1)
    leaf = (bytes.fromhex(ZEC["block_hash"](first))[::-1] + first[100:104] * 2
            + first[104:108] * 2 + sapling * 2 + work.to_bytes(32, "little")
            + bytes([1, 1, 0]) + (orchard * 2 + bytes(1)) * 2)
    return blake(b"ZcashHistory" + first[HEADER + 9:HEADER + 13], leaf)


def template(first, stamp):
    """Only replace the parent tip, history commitment, time and PoW fields."""
    block = fixture(103 if first is None else 104)
    work = bytearray.fromhex(block["work"])
    check(len(work) == WORK_SIZE and work[:8] == b"EQ21ZEC1", "unexpected work")
    raw = memoryview(work)[WORK_OFFSET:]
    if first is not None:
        raw[4:36] = bytes.fromhex(ZEC["block_hash"](first))[::-1]
        work[8:40] = history(first)
        tx = raw[HEADER + 1:]
        auth = blake(b"ZTxAuthHash_" + tx[8:12],
                     blake(b"ZTxAuthTransHash", tx[57:120])
                     + blake(b"ZTxAuthSapliH_v6", b"")
                     + blake(b"ZTxAuthOrchaH_v6", b"")
                     + blake(b"ZTxAuthIrnwdH_v6", b""))
        raw[68:100] = blake(b"ZcashBlockCommit", work[8:40] + auth + bytes(32))
    raw[100:104] = stamp.to_bytes(4, "little")
    raw[108:HEADER] = bytes(HEADER - 108)
    return bytes(work)


def notify(job, work):
    h = work[WORK_OFFSET:WORK_OFFSET + 108]
    cuts = (0, 4, 36, 68, 100, 104, 108)
    return [job, *(h[a:b].hex() for a, b in zip(cuts, cuts[1:])), True]


def publish(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
        temp = Path(scratch) / "staged"
        with temp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.link(temp, path)
    directory_fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


class Pair:
    """Persist an accepted child only after private Zebra accepts the same work."""

    def __init__(self, directory, binary, stock):
        self.path, self.binary, self.stock = directory, binary, stock
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        archive = directory / "bitcoin-history.hex"
        source = (VECTORS / archive.name).read_bytes()
        check(hashlib.sha256(source).hexdigest() ==
              "b4b3eaac69f4398e3b321db2f188ce9386958ea07e5093b090a5eb5b6f1b7e71", "foreign prefix")
        if not archive.exists():
            publish(archive, source)
        check(archive.read_bytes() == source, "foreign saved history")
        self.accepted = []
        for height in PINS:
            path = directory / f"{height}.json"
            if path.exists():
                check(self.height == height, "incomplete saved pair")
                block = json.loads(path.read_bytes())
                check(self.validate(block, restore=True), "invalid saved pair")

    @property
    def height(self):
        return 103 + len(self.accepted)

    @property
    def done(self):
        return self.height > 104

    def solved(self, work):
        return dict(fixture(self.height), work=work.hex())

    def prepare(self, now):
        prev = self.accepted[0] if self.accepted else None
        if prev:
            now = max(now, int.from_bytes(prev[100:104], "little") + SLOT)
        return template(prev, now)

    def validate(self, block, restore=False):
        height = self.height
        raw = bytes.fromhex(block["work"])[WORK_OFFSET:]
        check(len(raw) == 1651 and block == dict(fixture(height), work=block["work"]),
              "unexpected candidate data")
        parent = ZEC["block_hash"](raw)
        with tempfile.TemporaryDirectory(dir=self.path) as tmp:
            root = Path(tmp)
            shutil.copyfile(VECTORS / "bitcoin-history.hex", root / "bitcoin-history.hex")
            if self.accepted:
                shutil.copyfile(self.path / "103.json", root / "103.json")
            data = json.dumps(block, separators=(",", ":")).encode()
            (root / f"{height}.json").write_bytes(data)
            result = subprocess.run([self.binary, "fork-status", root], capture_output=True,
                                    stdin=subprocess.DEVNULL, timeout=90)
            if result.returncode == 1:
                return False
            result.check_returncode()
            state = json.loads(result.stdout)
            slot = height - 102
            check(state["height"] == height and state["parent_tip"] == parent
                  and state["shielded"] == (1_999_980_000 if slot == 1 else 0)
                  and state["nullifiers"] == slot * 2 and state["issued"] == slot * 208_333_333
                  and state["rewards"] == state["issued"] + (slot + 1) * 10_000
                  and state["transparent"] + state["shielded"] == state["initial"] + state["issued"],
                  "EQ21 history or balance mismatch")
            with ZEC["zebra"](self.stock, root / "validator", ZEC["port"]()) as api:
                ZEC["initialize"](api)
                for candidate in self.accepted + [raw]:
                    digest = ZEC["block_hash"](candidate)
                    check(rpc(api, "submitblock", candidate.hex()) is None, "Zebra rejected block")
                    ZEC["until"](lambda: ZEC["at_tip"](api, digest), 15, "Zebra tip")
                    check(rpc(api, "getblock", digest, 0) == candidate.hex(), "Zebra bytes differ")
            if not restore:
                publish(self.path / f"{height}.json", data)
            self.accepted.append(raw)
            print(json.dumps(dict(event="restored" if restore else "dual_accept", network=SCOPE,
                                  height=height, parent=parent, child=state["tip"],
                                  shielded=state["shielded"], rewards=state["rewards"],
                                  transparent=state["transparent"])), flush=True)
            return True

    def replicate(self):
        """Sync an empty peer over loopback and keep the validated result."""
        check(self.height == 105, "pair incomplete")
        live = ZEC["LIVE"]
        replica = self.path / "replica"
        with tempfile.TemporaryDirectory(dir=self.path) as temp:
            peer = Path(temp) / "peer"
            with live["child"](self.binary, "fork-serve", self.path) as server:
                until = time.monotonic() + 120
                addr = live["endpoint"](server, until)
                state = json.loads(subprocess.check_output(
                    [self.binary, "fork-sync", peer, addr], timeout=100))
                check(state == live["finish"](server, "archive", until)[0], "peer state differs")
            check(state["height"] == 104 and state["bitcoin_blocks"] == 103
                  and state["parent_tip"] == ZEC["block_hash"](self.accepted[-1])
                  and state["shielded"] == 0, "unexpected replica tip")
            for name in ["103.json", "104.json", "bitcoin-history.hex"]:
                data = (peer / name).read_bytes()
                check(data == (self.path / name).read_bytes(), "peer bytes differ")
                if replica.exists():
                    check(data == (replica / name).read_bytes(), "saved replica differs")
            split = fixture(103)["action"]["split"]
            for key, kind in [("send", "transparent"), ("shield", "shield")]:
                outpoint = f"{split[key]['txid']}:{split[key]['vout']}"
                row = json.loads(subprocess.check_output(
                    [self.binary, "fork-trace", peer, outpoint], timeout=90))
                check(row["chain"] == "bitcoin" and row["height"] == 102 and not row["unspent"]
                      and row["spent_by"]["kind"] == kind and row["spent_by"]["height"] == 103,
                      "inherited output trace mismatch")
            withdrawn = [o["value"] for o in state["utxos"] if o.get("kind") == "withdrawal"]
            check(withdrawn == [1_999_970_000], "withdrawal mismatch")
            if not replica.exists():
                peer.rename(replica)
        print(json.dumps(dict(event="peer_synced", network=SCOPE, height=104,
                              parent=state["parent_tip"], child=state["tip"],
                              withdrawal=withdrawn[0], rewards=state["rewards"])), flush=True)
        return state


def submission(params, job, work, prefix, target):
    if not (len(params) == 5 and all(isinstance(v, str) for v in params)):
        return 20, None
    worker, identifier, stamp, suffix, solution = params
    if worker != WORKER:
        return 24, None
    if identifier != job or stamp.lower() != work[140:144].hex():
        return 21, None
    if not (re.fullmatch("[a-fA-F0-9]{56}", suffix)
            and re.fullmatch("fd4005[a-f0-9]{2688}", solution.lower())):
        return 20, None
    solved = work[:148] + prefix + bytes.fromhex(suffix + solution) + work[WORK_OFFSET + HEADER:]
    if int(ZEC["block_hash"](solved[WORK_OFFSET:]), 16) > target:
        return 23, None
    return 0, solved


def send(sock, packet):
    sock.settimeout(8)
    sock.sendall(json.dumps(packet, separators=(",", ":")).encode() + b"\n")


def session(sock, pair, *, prefix, target=SHARE, clock=time.time):
    """One device, clean jobs, bounded lines and connection lifetime without auth."""
    check(0 < target <= CHILD and len(prefix) == 4, "bad session settings")
    subscribed = authorized = False
    pending = bytearray()
    expires = time.monotonic() + 25
    count = 0
    last = None
    job = work = None
    fixed_target = dict(id=None, method="mining.set_target", params=[f"{target:064x}"])
    while not pair.done:
        if authorized and (work is None or time.monotonic() >= expires):
            job = secrets.token_hex(8)
            work = pair.prepare(int(clock()))
            send(sock, dict(id=None, method="mining.notify", params=notify(job, work)))
            expires = time.monotonic() + 30
            count = 0
            print(f"job height={pair.height} id={job}", flush=True)
        remaining = expires - time.monotonic()
        if remaining <= 0:
            if not authorized:
                return
            continue
        if b"\n" not in pending:
            if len(pending) >= MAX_LINE:
                return
            sock.settimeout(remaining)
            try:
                part = sock.recv(MAX_LINE - len(pending))
            except TimeoutError:
                continue
            if not part:
                return
            pending.extend(part)
            continue
        line, _, pending = pending.partition(b"\n")
        count += 1
        if count > 64:
            return
        try:
            req = json.loads(line.decode("ascii"))
        except (ValueError, RecursionError):
            return
        if not isinstance(req, dict) or not isinstance(req.get("params", []), list):
            return
        mid, method, p = req.get("id"), req.get("method"), req.get("params", [])
        if type(mid) not in (str, int, type(None)) or len(str(mid)) > 64:
            return

        def reply(value, code=0):
            errors = {20: "Invalid request", 21: "Stale job", 22: "Duplicate",
                      23: "Low difficulty", 24: "Unauthorized", 25: "Not subscribed"}
            if code:
                print(f"reject height={pair.height} code={code}", flush=True)
            send(sock, dict(id=mid, result=value, error=[code, errors[code], None] if code else None))

        if method == "mining.subscribe" and not subscribed:
            subscribed = True
            reply([None, prefix.hex()])
        elif method == "mining.authorize" and not authorized:
            if not subscribed or p != [WORKER, "x"]:
                reply(False, 24 if subscribed else 25)
                return
            authorized = True
            print(f"authorized height={pair.height}", flush=True)
            reply(True)
            send(sock, fixed_target)
        elif method == "mining.suggest_target" and subscribed:
            # Match Wolf's advisory response without lowering the trial target.
            reply(True)
            send(sock, fixed_target)
        elif method == "mining.submit" and authorized:
            if p == last:
                reply(False, 22)
                continue
            code, solved = submission(p, job, work, prefix, target)
            if code:
                reply(False, code)
                continue
            if not pair.validate(pair.solved(solved)):
                reply(False, 20)
                continue
            last = p
            reply(True)
            work = None
        else:
            if not subscribed and method in ("mining.submit", "mining.suggest_target"):
                reply(False, 25)
            else:
                reply(False, 24 if method == "mining.submit" else 20)


def serve(pair, bind, allow, port):
    """No internet-wide clients. Filter again in process even with the host firewall."""
    client = ipaddress.IPv4Address(allow)
    address = ipaddress.IPv4Address(bind)
    check(client.is_global or client.is_loopback, "single WAN or loopback client required")
    check(address.is_global or address.is_loopback, "explicit unicast bind address required")
    check(address.is_loopback == client.is_loopback, "invalid scope")
    with socket.create_server((str(address), port), backlog=4) as listener:
        print(f"ready {SCOPE} port={port} next={pair.height} target={SHARE:064x}", flush=True)
        while not pair.done:
            sock, peer = listener.accept()
            with sock:
                if peer[0] != str(client):
                    continue
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "TCP_USER_TIMEOUT"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 90_000)
                try:
                    session(sock, pair, prefix=secrets.token_bytes(4))
                except (ConnectionError, TimeoutError):
                    print("session disconnected", flush=True)
        print("complete: two private blocks, listener closed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", required=True, type=Path)
    parser.add_argument("--stock", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--allow", default="127.0.0.1")
    parser.add_argument("--port", default=3333, type=int)
    args = parser.parse_args()
    for exe in (args.bin, args.stock):
        check(exe.is_file() and os.access(exe, os.X_OK), "validator unavailable")
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.state / "pool.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pair = Pair(args.state.resolve(), args.bin.resolve(), args.stock.resolve())
        if pair.height <= 104:
            serve(pair, args.bind, args.allow, args.port)
        pair.replicate()
