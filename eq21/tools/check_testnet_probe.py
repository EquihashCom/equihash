#!/usr/bin/env python3
"""Confirm a live BTC170 Zcash Testnet job from the miner's WAN. No shares."""
import argparse
import json
import re
import socket
import subprocess
import time


class TipChanged(ValueError):
    """A new tip arrived while checking the WAN job."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


# Get only the broker's public job bytes over the existing SSH channel.
# The broker is queried only after the server's readiness gate succeeds.
READ_PUBLIC_JOB = """eq21-hardware-status && python3 -IB - <<'PYTHON'
import socket
with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
    sock.settimeout(7)
    sock.connect('/run/eq21-hardware/work.sock')
    sock.sendall(b'get')
    packet = sock.recv(149)
    if len(packet) != 148:
        raise SystemExit('unavailable job')
    print(packet.hex())
PYTHON"""


def receive(stream):
    line = stream.readline(4097)
    require(len(line) <= 4096 and line.endswith(b"\n"), "invalid pool frame")
    packet = json.loads(line)
    require(isinstance(packet, dict), "invalid pool packet")
    return packet


def handshake(host, tip):
    with socket.create_connection((host, 3334), timeout=8) as sock, sock.makefile("rb") as stream:
        sock.settimeout(10)
        for i, name, args in [(1, "subscribe", ["btc170/probe"]), (2, "authorize", ["btc170.z15", "x"])]:
            sock.sendall(json.dumps(dict(id=i, method="mining." + name, params=args)).encode() + b"\n")
            reply = receive(stream)
            require(reply["id"] == i and not reply["error"], "handshake failed")
            if i == 1:
                result = reply["result"]
                require(isinstance(result, list) and len(result) == 2 and result[0] is None
                        and re.fullmatch("[0-9a-f]{8}", result[1]), "invalid nonce prefix")
            else:
                require(reply["result"] is True, "authorization failed")
        target, job = (receive(stream) for _ in range(2))
        require(target["method"] == "mining.set_target" and job["method"] == "mining.notify", "no work")
        fields = job["params"]
        widths = (16, 8, 64, 64, 64, 8, 8)
        require(isinstance(fields, list) and len(fields) == 8 and fields[7] is True
                and all(isinstance(v, str) and len(v) == w and re.fullmatch("[0-9a-f]+", v)
                        for v, w in zip(fields, widths)), "invalid job")
        require(fields[1] == "04000000", "unexpected header version")
        require(isinstance(target["params"], list) and len(target["params"]) == 1
                and re.fullmatch("[0-9a-f]{64}", target["params"][0]), "invalid target field")
        header = bytes.fromhex("".join(fields[1:7]))
        if header[4:36][::-1].hex() != tip:
            raise TipChanged("wrong previous block")
        require(abs(time.time() - int.from_bytes(header[100:104], "little")) < 150, "stale job")
        bits = int.from_bytes(header[104:108], "little")
        exp, mant = bits >> 24, bits & 0xffffff
        require(3 <= exp <= 32 and 0 < mant < 0x800000, "invalid target")
        require(int(target["params"][0], 16) == mant << (8 * (exp - 3)), "target mismatch")
        return bytes.fromhex(fields[0] + target["params"][0]) + header


def confirm(host, response):
    status, job = response.splitlines()
    state = json.loads(status)
    require(state["reference"] == "00000000d1145790a8694403d4063f323d499e655c83426834d4ce2f8dd4a2ee",
            "wrong Bitcoin block")
    require(type(state["height"]) is int and state["height"] >= 4_803_004, "invalid height")
    require(re.fullmatch("[0-9a-f]{296}", job), "invalid broker response")
    # A tip or template change in flight must never trigger a notification.
    if handshake(host, state["tip"]) != bytes.fromhex(job):
        return None
    return state["height"] + 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-host", required=True)
    parser.add_argument("--ip", required=True)
    args = parser.parse_args()
    for _ in range(2):
        status = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                 "--", args.ssh_host, READ_PUBLIC_JOB],
                                capture_output=True, timeout=110, text=True)
        if status.returncode:
            message = status.stdout.strip()
            print(message[:160] if message and not message.startswith("{") else "VPS readiness check unavailable")
            return status.returncode
        try:
            height = confirm(args.ip, status.stdout)
        except TipChanged:
            continue
        if height is not None:
            print("PASS BTC170 Zcash Testnet WAN job on height", height)
            return 0
    print("Waiting for a stable matching broker and WAN job")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
