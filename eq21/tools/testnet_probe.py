#!/usr/bin/env python3
"""One Zcash Testnet block carrying a Bitcoin reference. No EQ21 validation or solver."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import time

BTC = "00000000d1145790a8694403d4063f323d499e655c83426834d4ce2f8dd4a2ee"
TAG = ("BTC170:" + BTC).encode()
GENESIS = "05a60a92d99d85997cce3b87616c089f6124d7342af37106edc76126334a2c38"
CHECKPOINT = "00001e2c01b7e2c3896ca967685acdc56e20d08fa004729dff42135a1f641ce5"
SOCKET = "/run/eq21-hardware/work.sock"
EVIDENCE = Path("/srv/eq21zt/hardware")
WORKER = "btc170.z15"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def rpc(method, *params):
    cookie = Path("/srv/eq21zt/probe-rpc/.cookie").read_bytes().strip()
    conn = http.client.HTTPConnection("127.0.0.1", 19252, timeout=18)
    try:
        data = json.dumps(dict(id=1, jsonrpc="2.0", method=method, params=params))
        conn.request("POST", "/", data, {"Content-Type": "application/json",
                     "Authorization": "Basic " + base64.b64encode(cookie).decode()})
        response = conn.getresponse()
        require(response.status == 200, "RPC unavailable")
        packet = json.loads(response.read(12000000))
        require(not packet.get("error") and "result" in packet, "RPC refused " + method)
        return packet["result"]
    finally:
        conn.close()


def digest(header):
    return hashlib.sha256(hashlib.sha256(header).digest()).digest()[::-1]


def make_job(call, now):
    require(call("getinfo")["testnet"] is True and call("getblockhash", 0) == GENESIS,
            "wrong network")
    chain = call("getblockchaininfo")
    block = chain["bestblockhash"]
    require(chain["chain"] == "test" and chain["blocks"] >= 4803004
            and call("getblockhash", 4803004) == CHECKPOINT, "wrong checkpoint")
    require(call("getpeerinfo") and -90 <= now - call("getblockheader", block, True)["time"] < 300,
            "offline or stale")
    g = call("getblocktemplate", {"mode": "template"})
    require(g["previousblockhash"] == block and g["height"] == chain["blocks"] + 1
            and g["version"] == 4 and g["mintime"] <= g["curtime"] <= g["maxtime"]
            and abs(g["curtime"] - now) < 120, "stale template")
    coin = bytes.fromhex(g["coinbasetxn"]["data"])
    require(coin.count(TAG) == 1, "missing or ambiguous Bitcoin reference")
    bits = int(g["bits"], 16)
    exp, mant = bits >> 24, bits & 0xffffff
    require(3 <= exp <= 32 and 0 < mant < 0x800000, "compact target")
    target = mant << (8 * (exp - 3))
    require(target == int(g["target"], 16), "wrong target")
    roots = g["defaultroots"]
    require(roots["blockcommitmentshash"] == g["blockcommitmentshash"], "inconsistent roots")
    hashes = [block, roots["merkleroot"], g["blockcommitmentshash"]]
    require(all(re.fullmatch("[0-9a-fA-F]{64}", h) for h in hashes), "invalid root")
    header = (bytes.fromhex("04000000") + b"".join(bytes.fromhex(h)[::-1] for h in hashes)
              + g["curtime"].to_bytes(4, "little") + bits.to_bytes(4, "little"))
    n = len(g["transactions"]) + 1
    require(n <= 65535, "too many transactions")
    count = bytes([n]) if n < 253 else b"\xfd" + n.to_bytes(2, "little")
    body = count + coin + b"".join(bytes.fromhex(t["data"]) for t in g["transactions"])
    candidate = header + bytes(32) + bytes.fromhex("fd4005") + bytes(1344) + body
    require(len(candidate) <= 2000000, "oversize candidate")
    require(call("getblocktemplate", {"mode": "proposal", "data": candidate.hex()}) is None,
            "proposal rejected")
    require(call("getbestblockhash") == block, "tip changed during proposal")
    return secrets.token_bytes(8) + target.to_bytes(32, "big") + header, body


def save(path, data):
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def submit(call, directory, public, body, work):
    if len(work) != 1387 or work[:8] != public[:8]:
        return b"stale"
    if work[40:43] != bytes.fromhex("fd4005"):
        return b"invalid"
    header = public[40:] + work[8:]
    block_hash = digest(header)
    if block_hash > public[8:40]:
        return b"low"
    if call("getbestblockhash") != header[4:36][::-1].hex():
        return b"stale"
    data = header + body
    path = directory / (block_hash.hex() + ".block")
    if path.exists():
        return b"duplicate"
    save(path, data)
    # Refuse to resubmit or replace a candidate if the RPC outcome is unknown.
    pending = directory / "pending"
    save(pending, block_hash.hex().encode())
    result = call("submitblock", data.hex())
    if result == "rejected":
        pending.rename(path.with_suffix(".rejected"))
        return b"invalid"
    require(result is None, "submission outcome requires reconciliation")
    require(call("getblock", block_hash.hex(), 0) == data.hex(), "parent bytes differ")
    height = call("getblock", block_hash.hex(), 1)["height"]
    require(call("getblockhash", height) == block_hash.hex(), "not on active chain")
    pending.rename(directory / "accepted")
    print("Testnet block accepted", height, block_hash.hex(), "BTC170", BTC, flush=True)
    return b"accepted"


def broker():
    for name in ("pending", "accepted"):
        require(not (EVIDENCE / name).exists(), "prior submission exists")
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(SOCKET)
        os.chmod(SOCKET, 0o660)
        listener.listen(2)
        listener.settimeout(2)
        current = None
        last_check = 0
        while True:
            if current is None or time.monotonic() - last_check >= 2:
                try:
                    if (current is None or time.monotonic() - started >= 25
                            or rpc("getbestblockhash") != current[44:76][::-1].hex()):
                        current, body = make_job(rpc, int(time.time()))
                        started = time.monotonic()
                        Path(SOCKET).with_name("ready").touch()
                        print("Testnet proposal passed", current[:8].hex(), flush=True)
                    last_check = time.monotonic()
                except (OSError, KeyError, ValueError, http.client.HTTPException):
                    current = None
                    Path(SOCKET).with_name("ready").unlink(missing_ok=True)
                    time.sleep(12)
                    continue
            try:
                sock, _ = listener.accept()
            except TimeoutError:
                continue
            with sock:
                sock.settimeout(3)
                try:
                    request = sock.recv(1500)
                except OSError:
                    continue
                result = (current if request == b"get"
                          else submit(rpc, EVIDENCE, current, body, request))
                try:
                    sock.sendall(result)
                except OSError:
                    pass
                if result == b"accepted":
                    return


def query(request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(7 if request == b"get" else 85)
        conn.connect(SOCKET)
        conn.sendall(request)
        return conn.recv(180)


def worker(sock, ask=query):
    subscribed = authorized = False
    prefix = secrets.token_bytes(4)
    public = None
    buffer = bytearray()
    start = budget = time.monotonic()
    last = 0
    count = 0

    def send(**packet):
        sock.settimeout(6)
        sock.sendall(json.dumps(packet, separators=(",", ":")).encode() + b"\n")

    while True:
        now = time.monotonic()
        if not authorized and now - start > 25:
            return
        if now - budget > 30:
            budget, count = now, 0
        if authorized and now - last >= 2:
            work = ask(b"get")
            require(len(work) == 148, "no qualified job")
            if public != work:
                public = work
                send(id=None, method="mining.set_target", params=[work[8:40].hex()])
                offsets = (40, 44, 76, 108, 140, 144, 148)
                fields = [work[a:b].hex() for a, b in zip(offsets, offsets[1:])]
                send(id=None, method="mining.notify", params=[work[:8].hex(), *fields, True])
            last = now
        if b"\n" not in buffer:
            if len(buffer) >= 4096:
                return
            sock.settimeout(2)
            try:
                chunk = sock.recv(4096 - len(buffer))
            except TimeoutError:
                continue
            if not chunk:
                return
            buffer.extend(chunk)
            continue
        count += 1
        if count > 64:
            return
        line, _, buffer = buffer.partition(b"\n")
        msg = json.loads(line.decode("ascii"))
        if not isinstance(msg, dict):
            return
        ident, method, params = msg.get("id"), msg.get("method"), msg.get("params", [])
        if type(ident) not in (int, str, type(None)) or len(str(ident)) > 64 or type(params) is not list:
            return
        if method == "mining.subscribe" and not subscribed:
            subscribed = True
            send(id=ident, result=[None, prefix.hex()], error=None)
        elif method == "mining.authorize" and subscribed and not authorized:
            if params != [WORKER, "x"]:
                send(id=ident, result=False, error=[24, "Unauthorized", None])
                return
            authorized = True
            send(id=ident, result=True, error=None)
        elif method == "mining.suggest_target" and subscribed:
            send(id=ident, result=True, error=None)
            if public:
                send(id=None, method="mining.set_target", params=[public[8:40].hex()])
        elif method == "mining.submit" and authorized and public:
            result = b"invalid"
            if len(params) == 5 and all(isinstance(x, str) for x in params):
                user, job, stamp, nonce, proof = params
                if user != WORKER:
                    result = b"unauthorized"
                elif job != public[:8].hex() or stamp.lower() != public[140:144].hex():
                    result = b"stale"
                elif re.fullmatch("[0-9a-fA-F]{56}", nonce) and re.fullmatch("fd4005[0-9a-f]{2688}", proof.lower()):
                    result = ask(public[:8] + prefix + bytes.fromhex(nonce + proof))
            if result == b"accepted":
                send(id=ident, result=True, error=None)
                return
            codes = {b"stale": 21, b"duplicate": 22, b"low": 23, b"unauthorized": 24}
            send(id=ident, result=False, error=[codes.get(result, 20), "Rejected", None])
        else:
            send(id=ident, result=False, error=[20, "Unsupported", None])


def serve():
    host, client = (ipaddress.IPv4Address(os.environ[k]) for k in ("BIND", "ALLOW"))
    require(host.is_global and client.is_global and host != client, "invalid addresses")
    require(len(query(b"get")) == 148, "no Testnet job")
    with socket.create_server((str(host), 3334), backlog=2) as listener:
        listener.settimeout(6)
        print("Ready for one Testnet block referencing BTC170", flush=True)
        while True:
            try:
                sock, peer = listener.accept()
            except TimeoutError:
                require(len(query(b"get")) == 148, "job expired")
                continue
            with sock:
                if peer[0] != str(client):
                    continue
                try:
                    worker(sock)
                except (ValueError, RecursionError, OSError):
                    pass


if __name__ == "__main__":
    if sys.argv[1:] == ["broker"]:
        broker()
    elif sys.argv[1:] == ["serve"]:
        serve()
    else:
        sys.exit("expected broker or serve")
