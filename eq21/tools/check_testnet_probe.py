#!/usr/bin/env python3
"""Confirm a live BTC170 Zcash Testnet job from the miner's WAN. No shares."""
import argparse
import json
import socket
import subprocess
import time


def require(condition, message):
    if not condition:
        raise ValueError(message)


def handshake(host, tip):
    with socket.create_connection((host, 3334), timeout=8) as sock, sock.makefile("rb") as stream:
        sock.settimeout(10)
        for i, name, args in [(1, "subscribe", ["btc170/probe"]), (2, "authorize", ["btc170.z15", "x"])]:
            sock.sendall(json.dumps(dict(id=i, method="mining." + name, params=args)).encode() + b"\n")
            reply = json.loads(stream.readline(4096))
            require(reply["id"] == i and not reply["error"], "handshake failed")
            if i == 1:
                require(len(bytes.fromhex(reply["result"][1])) == 4, "invalid nonce prefix")
            else:
                require(reply["result"] is True, "authorization failed")
        target, job = (json.loads(stream.readline(4096)) for _ in range(2))
        require(target["method"] == "mining.set_target" and job["method"] == "mining.notify", "no work")
        fields = job["params"]
        require(len(fields) == 8 and fields[7] is True, "invalid job")
        header = bytes.fromhex("".join(fields[1:7]))
        require(len(header) == 108 and header[4:36][::-1].hex() == tip, "wrong previous block")
        require(abs(time.time() - int.from_bytes(header[100:104], "little")) < 150, "stale job")
        bits = int.from_bytes(header[104:108], "little")
        exp, mant = bits >> 24, bits & 0xffffff
        require(3 <= exp <= 32 and 0 < mant < 0x800000, "invalid target")
        require(int(target["params"][0], 16) == mant << (8 * (exp - 3)), "target mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-host", required=True)
    parser.add_argument("--ip", required=True)
    args = parser.parse_args()
    status = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                             "--", args.ssh_host, "eq21-hardware-status"],
                            capture_output=True, timeout=110, text=True)
    if status.returncode:
        print(status.stdout.strip()[:160] or "VPS readiness check unavailable")
        return status.returncode
    state = json.loads(status.stdout)
    require(state["reference"] == "00000000d1145790a8694403d4063f323d499e655c83426834d4ce2f8dd4a2ee",
            "wrong Bitcoin block")
    handshake(args.ip, state["tip"])
    print("PASS BTC170 Zcash Testnet WAN job on height", state["height"] + 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
