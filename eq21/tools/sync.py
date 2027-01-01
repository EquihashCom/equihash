#!/usr/bin/env python3
"""Check a two-block EQ21 transfer over loopback using disposable node directories."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import time


TIMEOUT = 150
# Per-height totals in satoshis, followed by counts. Each reward includes a fee.
FIELDS = ("reserve", "shielded", "transparent", "rewards", "claims", "nullifiers")
EXPECTED = (
    (10_000_000_000, 0, 0, 0, 0, 0),
    (5_000_000_000, 4_999_990_000, 0, 208_343_333, 1, 2),
    (5_000_000_000, 0, 4_999_980_000, 416_686_666, 1, 4),
)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def publication_interval(log):
    events = [line.split() for line in log.splitlines() if line.startswith(b"published ")]
    check(len(events) == 2 and all(
        len(event) == 3 and event[1] == str(height).encode() and event[2].isdigit()
        for height, event in enumerate(events, 1)
    ), "expected publication timestamps for heights one and two")
    delta_ms = int(events[1][2]) - int(events[0][2])
    check(24_900 <= delta_ms <= 27_000, f"publication interval outside tolerance at {delta_ms} ms")
    return delta_ms


def run(binary, command, directory, *args, height):
    """Every invocation starts a new process. A rejected block must fail cleanly."""
    try:
        result = subprocess.run(
            [binary, command, directory, *map(str, args)], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{command} timed out") from None
    if height is None:
        check(0 < result.returncode < 100, "corrupt state was accepted or caused a crash")
        return
    check(result.returncode == 0, f"{command} exited with code {result.returncode}")
    if command == "produce" and "--paced" in args:
        delta = publication_interval(result.stderr)
        print(f"PASS measured publication interval {delta / 1000:.3f} seconds", flush=True)
    lines = result.stdout.splitlines()
    check(lines, f"{command} returned no state")
    state = json.loads(lines[-1])
    check(isinstance(state, dict) and type(state.get("height")) is int
          and state["height"] == height, f"{command} did not reach height {height}")
    check(type(state.get("timestamp")) is int and state["timestamp"] >= 0,
          f"invalid timestamp at height {height}")
    check(isinstance(state.get("tip"), str) and re.fullmatch(r"[a-fA-F0-9]{64}", state["tip"]),
          f"invalid tip at height {height}")
    for field, value in zip(FIELDS, EXPECTED[height]):
        check(type(state.get(field)) is int and state[field] == value,
              f"wrong {field} after {command} at height {height}, expected {value}")
    return state


@contextmanager
def serve(binary, directory):
    """Wait for a flushed loopback endpoint without consuming a peer connection."""
    with subprocess.Popen([binary, "serve", directory], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as node:
        try:
            deadline = time.monotonic() + TIMEOUT
            line = b""
            while b"\n" not in line:
                ready, _, _ = select.select([node.stdout], [], [], max(0, deadline - time.monotonic()))
                check(ready, "server startup timed out")
                data = os.read(node.stdout.fileno(), 64)
                check(data and len(line) + len(data) <= 64, "missing or invalid server address")
                line += data
            address = line.splitlines()[0].decode("ascii")
            match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", address)
            check(match and int(match[1]) <= 65535, "server did not advertise a loopback port")
            yield address
            check(node.poll() is None, "server exited unexpectedly")
        finally:
            node.terminate()
            try:
                node.wait(timeout=5)
            except subprocess.TimeoutExpired:
                node.kill()
                node.wait()
                raise ValueError("server failed to stop") from None


def block(directory, height):
    data = json.loads((directory / f"{height}.json").read_bytes())
    check(isinstance(data, dict) and data.get("height") == height
          and type(data["height"]) is int and type(data.get("timestamp")) is int
          and isinstance(data.get("action"), dict) and "previous" in data
          and isinstance(data.get("work"), str)
          and re.fullmatch(r"(?:[0-9a-fA-F]{2})+", data["work"]),
          f"invalid saved block {height}")
    return data


def reject_corruption(binary, directory, first, second, expected):
    path = directory / "2.json"
    original = path.read_bytes()
    work = second["work"]
    changed = ("1" if work[0] == "0" else "0") + work[1:]
    try:
        # Control for differences in the JSON serializer before changing one field.
        path.write_text(json.dumps(second), encoding="utf-8")
        check(run(binary, "status", directory, height=2) == expected, "JSON round trip changed state")
        for change in ({"work": changed}, {"timestamp": first["timestamp"] + 24}):
            path.write_text(json.dumps({**second, **change}), encoding="utf-8")
            run(binary, "status", directory, height=None)
    finally:
        path.write_bytes(original)
    check(run(binary, "status", directory, height=2) == expected, "restored chain did not verify")


def exercise(binary, root, paced=False, save=None):
    source, peer = root / "producer", root / "replica"
    source.mkdir()
    peer.mkdir()
    genesis = run(binary, "status", peer, height=0)
    options = ["--paced"] if paced else []
    tip = run(binary, "produce", source, *options, height=2)
    check(run(binary, "status", source, height=2) == tip, "producer restart changed state")
    first, second = block(source, 1), block(source, 2)
    check(tip["timestamp"] == second["timestamp"] == first["timestamp"] + 25,
          "expected consecutive block timestamps exactly 25 seconds apart")

    with serve(binary, source) as address:
        one = run(binary, "sync", peer, address, 1, height=1)
    check(one["timestamp"] == first["timestamp"] and block(peer, 1) == first
          and not (peer / "2.json").exists(), "height-limited sync persisted incorrect blocks")
    check(run(binary, "status", peer, height=1) == one, "replica restart changed height-one state")
    check(len({genesis["tip"], one["tip"], tip["tip"]}) == 3, "expected three distinct tips")

    with serve(binary, source) as address:
        check(run(binary, "sync", peer, address, height=2) == tip, "resumed sync disagrees")
        check(block(peer, 1) == first and block(peer, 2) == second, "replica blocks disagree")
        check(run(binary, "sync", peer, address, 2, height=2) == tip, "repeat sync changed state")
        check(run(binary, "status", peer, height=2) == tip, "replica failed after repeat sync")
        check(run(binary, "rollback", peer, 0, height=0) == genesis, "rollback changed genesis")
        check(not any((peer / f"{i}.json").exists() for i in (1, 2)), "rollback left block files")
        check(run(binary, "status", peer, height=0) == genesis, "rollback did not persist")
        check(run(binary, "sync", peer, address, height=2) == tip, "resync disagrees")

    check(block(peer, 1) == first and block(peer, 2) == second, "resynced blocks disagree")
    check(run(binary, "status", peer, height=2) == tip, "offline replica failed to replay")
    reject_corruption(binary, peer, first, second, tip)
    if save is not None:
        save.mkdir()
        for height in (1, 2):
            name = f"{height}.json"
            (save / name).write_bytes((peer / name).read_bytes() + b"\n")
    print(f"PASS loopback sync, restart, repeat sync, rollback and resync to tip {tip['tip']}")
    print(f"PASS block timestamps {one['timestamp']} and {tip['timestamp']} differ by 25 seconds")
    print(f"PASS shielded {one['shielded']} sat, withdrew {tip['transparent']} sat, "
          f"{tip['claims']} claim and {tip['nullifiers']} nullifiers")
    print("PASS replica rejected altered work and a changed 24-second timestamp on disk")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True, help="Compiled eq21d executable")
    parser.add_argument("--paced", action="store_true",
                        help="Wait for real-time block production and check publication times")
    parser.add_argument("--save", type=Path, help="Export two public test blocks into a new directory")
    args = parser.parse_args()
    binary = args.bin.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="eq21-sync-") as scratch:
        exercise(binary, Path(scratch), args.paced, args.save)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"FAIL {exc.strerror if isinstance(exc, OSError) else exc}")
