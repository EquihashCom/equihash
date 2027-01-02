#!/usr/bin/env python3
"""Loopback-only Z15 bridge for the private EQ21 fork. No built-in solver."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import socket
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ASIC = runpy.run_path(str(HERE / "asic_pair.py"))
ZEC = ASIC["ZEC"]
check, rpc = ASIC["check"], ZEC["rpc"]
HISTORY = ASIC["VECTORS"] / "bitcoin-history.hex"
FORK = 102
SNAPSHOT = 965000
SNAPSHOT_TIP = "00000000000000000001595977e6000ce56129f5c9b4073e31ccc30b90b97da9"
END = ASIC["WORK_OFFSET"] + ZEC["HEADER"]
MAX_BLOCK = 32768


@contextlib.contextmanager
def parents(stock, template):
    """An independent validator, Wolf template provider and stock P2P peer."""
    check(not stock.samefile(template), "two different Zebra builds required")
    with tempfile.TemporaryDirectory(prefix="eq21-local-") as temp, contextlib.ExitStack() as stack:
        root = Path(temp)
        start, port = stack.enter_context, ZEC["port"]
        peer_port = port()
        validator = start(ZEC["zebra"](stock, root / "validator", port()))
        peer = start(ZEC["zebra"](stock, root / "peer", peer_port))
        provider = start(ZEC["zebra"](template, root / "provider", port(), peer_port))
        for api in (validator, peer, provider):
            ZEC["initialize"](api)
        yield validator, provider, peer


def raw_parent(block):
    work = bytes.fromhex(block["work"])
    check(work[:8] == b"EQ21ZEC1" and END < len(work) <= END + 256 and work[END] == 1,
          "unexpected local parent envelope")
    return work[ASIC["WORK_OFFSET"]:]


def tips(apis, parent):
    check(all(rpc(api, "getbestblockhash") == parent for api in apis), "parent tip changed")


def submit(apis, raw):
    # Only two direct submissions. The third node gets the solved block over P2P.
    parent = ZEC["block_hash"](raw)
    tips(apis, raw[4:36][::-1].hex())
    for api in apis[:2]:
        check(rpc(api, "submitblock", raw.hex()) is None, "parent submission failed")
    for api in apis:
        ZEC["until"](lambda: ZEC["at_tip"](api, parent), 20, "parent tip")
        check(rpc(api, "getblock", parent, 0) == raw.hex(), "parent readback differs")
    tips(apis, parent)
    return parent


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def child_session(binary, chain):
    """Keep the authenticated Bitcoin selection in one local child process."""
    local, remote = socket.socketpair()
    with local, remote, local.makefile("rb") as stream, subprocess.Popen(
            [binary, "fork-session", chain], stdin=remote, stdout=remote) as child:
        remote.close()

        def receive():
            line = stream.readline(MAX_BLOCK * 2)
            check(line.endswith(b"\n"), "incomplete child response")
            return json.loads(line)

        def call(command, *paths):
            if command == "work":
                payload = dict(job=str(paths[0]))
                if len(paths) == 2:
                    with paths[1].open("rb") as action:
                        data = action.read(MAX_BLOCK + 1)
                    check(len(data) <= MAX_BLOCK, "oversized action")
                    payload["action"] = json.loads(data)
            elif command in ("check", "append"):
                payload = dict(file=str(paths[0]))
            else:
                check(command == "status", "unexpected session command")
                payload = {}
            packet = json.dumps({command: payload}, separators=(",", ":")).encode() + b"\n"
            check(len(packet) <= MAX_BLOCK, "oversized child request")
            local.sendall(packet)
            reply = receive()
            if command == "check" and "error" in reply:
                return None
            check("error" not in reply, "child rejected request")
            return reply

        try:
            local.settimeout(12 * 3600)
            initial = receive()
            local.settimeout(120)
            check(call("status") == initial, "inconsistent startup")
            yield call
        finally:
            try:
                local.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(5)



class Continuous:
    def __init__(self, args, apis, session=None):
        self.args, self.apis = args, apis
        self.chain = args.state / "chain"
        self.pending = args.state / "pending.json"
        self.ready()
        self.session = session
        self.base = FORK
        if getattr(args, "snapshot_lab", False):
            check(session is not None, "snapshot requires persistent validator")
            self.base = SNAPSHOT
            self.state = self.run("status")
            check(self.state["base"] == self.base and self.state["bitcoin_tip"] == SNAPSHOT_TIP
                  and self.state["bitcoin_blocks"] == 0, "wrong snapshot experiment")
        else:
            if self.chain.exists():
                check(not self.chain.is_symlink() and (self.chain / HISTORY.name).is_file()
                      and not os.path.lexists(self.chain / "snapshot.dat"),
                      "only a Bitcoin regtest history directory is supported")
                self.state = self.run("status")
            else:
                self.state = self.run("init", HISTORY)
            check(self.state["height"] >= FORK and self.state["bitcoin_tip"] ==
                  "27fe528ee6aa17b7206ad5ce73585f7cbcdbe4659b423d90db2657e10cdbf1e6",
                  "wrong Bitcoin regtest fork")
        # Each startup uses fresh isolated parents. Replay only committed blocks.
        parent = ZEC["GENESIS"]
        for h in range(self.base + 1, self.height):
            with (self.chain / f"{h}.json").open("rb") as stream:
                data = stream.read(MAX_BLOCK + 1)
            check(len(data) <= MAX_BLOCK, "oversize saved block")
            raw = raw_parent(json.loads(data))
            check(raw[4:36][::-1].hex() == parent, "disconnected saved work")
            parent = submit(apis, raw)
        check(self.state["parent_tip"] == parent, "restored parent disagrees with child")

    def ready(self):
        check(not os.path.lexists(self.pending), "pending submission requires manual reconciliation")

    @property
    def height(self):
        return self.state["height"] + 1

    @property
    def done(self):
        return self.args.stop_height is not None and self.height > self.args.stop_height

    def run(self, command, *paths):
        if self.session is not None:
            return self.session(command, *paths)
        result = subprocess.run([self.args.bin, "fork-" + command, self.chain, *paths],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        if command == "check" and result.returncode == 1:
            return None
        result.check_returncode()
        return json.loads(result.stdout)

    def prepare(self, now):
        self.ready()
        prev = self.state["parent_tip"]
        tips(self.apis, prev)
        with tempfile.TemporaryDirectory(dir=self.args.state) as temp:
            job = Path(temp) / "job.json"
            stamp = ZEC["prepare"](self.apis[1], job, self.height - self.base, prev)
            args = [job]
            if self.args.actions is not None:
                action = self.args.actions / f"{self.height}.json"
                if os.path.lexists(action):
                    check(action.is_file() and not action.is_symlink(), "invalid action file")
                    args.append(action)
            proposal = self.run("work", *args)
        block = proposal["block"]
        parent = raw_parent(block)
        check(block["height"] == self.height and block["previous"] == self.state["tip"]
              and block["timestamp"] == self.state["timestamp"] + ASIC["SLOT"]
              and parent[4:36][::-1].hex() == prev
              and int.from_bytes(parent[100:104], "little") == stamp
              and parent[108:ZEC["HEADER"]] == bytes(ZEC["HEADER"] - 108)
              and re.fullmatch("[0-9a-f]{64}", proposal["candidate"]), "bad work template")
        self.proposal = proposal
        return bytes.fromhex(block["work"])

    def solved(self, work):
        return dict(self.proposal["block"], work=work.hex())

    def validate(self, block):
        self.ready()
        data = json.dumps(block, separators=(",", ":")).encode()
        check(len(data) <= MAX_BLOCK, "oversized solved block")
        with tempfile.TemporaryDirectory(dir=self.args.state) as temp:
            path = Path(temp) / "block.json"
            path.write_bytes(data)
            after = self.run("check", path)
        if after is None:
            return False
        raw = raw_parent(block)
        parent = ZEC["block_hash"](raw)
        check(after["height"] == self.height and after["tip"] == self.proposal["candidate"]
              and after["parent_tip"] == parent, "unexpected checked tips")
        check(self.run("status") == self.state, "child changed during check")
        # From this durable write until both chains are verified, any unexpected
        # result stops the loop. Never automatically retry an uncertain RPC.
        ASIC["publish"](self.pending, data)
        submit(self.apis, raw)
        check(self.run("append", self.pending) == after and self.run("status") == after,
              "child commit or restart mismatch")
        committed = self.chain / f"{self.height}.json"
        check(json.loads(committed.read_bytes()) == block, "persisted child differs")
        tips(self.apis, parent)
        self.pending.unlink()
        sync_directory(self.args.state)
        self.state = after
        print(json.dumps(dict(event="dual_accept", network=ASIC["SCOPE"] if self.base == FORK else "private-NU8-BTC-snapshot", height=after["height"],
                              child=after["tip"], parent=parent, shielded=after["shielded"],
                              rewards=after["rewards"])), flush=True)
        return True


def serve(pool, port):
    with socket.create_server(("127.0.0.1", port), backlog=1) as listener:
        listener.settimeout(30)
        print(f"ready loopback port={listener.getsockname()[1]} next={pool.height}", flush=True)
        while not pool.done:
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            with client:
                try:
                    ASIC["session"](client, pool, prefix=secrets.token_bytes(4))
                except (ConnectionError, TimeoutError):
                    pool.ready()
                    print("private worker disconnected", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("bin", "stock", "template", "state"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--port", type=int, default=3333)
    parser.add_argument("--stop-height", type=int, help="inclusive EQ21 height")
    parser.add_argument("--actions", type=Path, help="optional HEIGHT.json files, otherwise empty")
    parser.add_argument("--snapshot-lab", action="store_true",
                        help="verify chain/snapshot.dat and chain/inputs.txt before starting")
    args = parser.parse_args()
    check(0 < args.port <= 65535, "invalid local port")
    check(args.stop_height is None or args.stop_height > (SNAPSHOT if args.snapshot_lab else FORK), "invalid final height")
    check(args.actions is None or args.actions.is_dir(), "missing action directory")
    for name in ("bin", "stock", "template"):
        path = getattr(args, name).resolve(strict=True)
        check(path.is_file() and os.access(path, os.X_OK), "missing executable")
        setattr(args, name, path)
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.state / "pool.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(not os.path.lexists(args.state / "pending.json"), "pending submission")
        with contextlib.ExitStack() as stack:
            session = None
            if args.snapshot_lab:
                chain = args.state / "chain"
                check(not chain.is_symlink() and (chain / "snapshot.dat").is_file()
                      and (chain / "inputs.txt").is_file(), "missing snapshot state")
                session = stack.enter_context(child_session(args.bin, chain))
            apis = stack.enter_context(parents(args.stock, args.template))
            pool = Continuous(args, apis, session)
            if not pool.done:
                serve(pool, args.port)


if __name__ == "__main__":
    main()
