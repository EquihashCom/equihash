#!/usr/bin/env python3
"""Verify one 24-block EQ21 subsidy interval and loopback replication."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import time


BLOCKS = 24
SECONDS = 25
SUBSIDY = 50 * 100_000_000
FEES = 2 * 10_000
FIELDS = ("reserve", "shielded", "transparent", "rewards", "claims", "nullifiers")
DEFAULT_BIN = Path(__file__).resolve().parents[1] / ".local/iron-build/release/eq21d"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def run(binary, command, directory, *args, reject=False):
    try:
        result = subprocess.run(
            [binary, command, directory, *map(str, args)], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=600 if command == "mine" else 180,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{command} timed out") from None
    if reject:
        check(0 < result.returncode < 100, "divergent sync succeeded or crashed")
        check(b"divergent chain" in result.stderr.lower(), "unexpected sync rejection")
        return
    check(result.returncode == 0, f"{command} failed with code {result.returncode}")
    lines = result.stdout.splitlines()
    check(lines, f"{command} returned no status")
    state = json.loads(lines[-1])
    check(isinstance(state, dict) and isinstance(state.get("tip"), str)
          and re.fullmatch(r"[0-9a-fA-F]{64}", state["tip"]), f"bad tip after {command}")
    for key in ("height", "timestamp", *FIELDS):
        check(type(state.get(key)) is int and state[key] >= 0, f"bad {key} after {command}")
    return state


def expect(state, height, values):
    check(state["height"] == height, f"expected height {height}")
    for key, value in zip(FIELDS, values):
        check(state[key] == value, f"expected {key}={value} at height {height}")
    total = sum(state[key] for key in FIELDS[:4])
    check(total == 2 * SUBSIDY + height * SUBSIDY // BLOCKS,
          f"budget mismatch at height {height}")


@contextmanager
def server(binary, directory):
    with subprocess.Popen([binary, "serve", directory], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0) as process:
        try:
            deadline = time.monotonic() + 180
            line = b""
            while not line.endswith(b"\n"):
                timeout = max(0, deadline - time.monotonic())
                ready, _, _ = select.select([process.stdout], [], [], timeout)
                check(ready, "server startup timed out")
                byte = process.stdout.read(1)
                check(byte and len(line) < 64, "missing server address")
                line += byte
            match = re.fullmatch(rb"127\.0\.0\.1:([1-9][0-9]{0,4})\r?\n", line)
            check(match and int(match[1]) <= 65535, "expected a loopback port")
            yield line.strip().decode("ascii")
            check(process.poll() is None, "server stopped during sync")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise ValueError("server failed to stop") from None


def blocks(directory):
    return {f.name: f.read_bytes() for f in directory.glob("*.json")}


def exercise(binary, root):
    source, peer, fork = (root / name for name in ("source", "peer", "fork"))
    for directory in (source, peer, fork):
        directory.mkdir()
    genesis = run(binary, "status", source)
    expect(genesis, 0, (10_000_000_000, 0, 0, 0, 0, 0))
    payment = run(binary, "produce", source)
    expect(payment, 2, (5_000_000_000, 0, 4_999_980_000, 416_686_666, 1, 4))
    prefix = blocks(source)
    final = run(binary, "mine", source, BLOCKS)
    expect(final, BLOCKS, (5_000_000_000, 0, 4_999_980_000, SUBSIDY + FEES, 1, 4))
    check(run(binary, "status", source) == final, "source replay differs")
    chain = blocks(source)
    for height in range(1, BLOCKS + 1):
        name = f"{height}.json"
        check(name in chain, f"missing saved block {height}")
        block = json.loads(chain[name])
        check(isinstance(block, dict) and type(block.get("height")) is int
              and block["height"] == height, f"wrong saved height {height}")
        check(type(block.get("timestamp")) is int
              and block["timestamp"] == genesis["timestamp"] + height * SECONDS,
              f"wrong timestamp at height {height}")
        if height <= 2:
            check(prefix.get(name) == chain[name], "mining changed the payment blocks")
    check(payment["timestamp"] == genesis["timestamp"] + 2 * SECONDS
          and final["timestamp"] == genesis["timestamp"] + 600, "status clock differs")
    print(f"PASS 24 timestamp steps of 25 seconds, {SUBSIDY} subsidy + {FEES} fees", flush=True)

    independent = run(binary, "mine", fork, 1)
    expect(independent, 1, (10_000_000_000, 0, 0, SUBSIDY // BLOCKS, 0, 0))
    before = blocks(fork)
    check("1.json" in before and before["1.json"] != chain["1.json"], "expected a distinct fork")
    with server(binary, source) as address:
        check(run(binary, "sync", peer, address, BLOCKS) == final, "replica disagrees")
        run(binary, "sync", fork, address, BLOCKS, reject=True)
    check(run(binary, "status", peer) == final, "offline replica replay differs")
    check(blocks(peer) == chain, "replica files differ")
    check(blocks(fork) == before and run(binary, "status", fork) == independent,
          "rejected sync modified the divergent branch")
    print(f"PASS 24-block loopback sync and offline restart at tip {final['tip']}")
    print("PASS divergent one-block branch unchanged after rejected sync")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, default=DEFAULT_BIN, help="Compiled eq21d executable")
    binary = parser.parse_args().bin.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="eq21-epoch-") as scratch:
        exercise(binary, Path(scratch))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"FAIL {exc.strerror if isinstance(exc, OSError) else exc}")
