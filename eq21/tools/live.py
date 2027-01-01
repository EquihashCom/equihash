#!/usr/bin/env python3
"""Observe two paced EQ21 blocks arriving on a separate loopback replica."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import runpy
import select
import subprocess
import sys
import tempfile
import time


# Load the same fixture assertions even when Python is run in isolated mode.
sync = runpy.run_path(str(Path(__file__).resolve().with_name("sync.py")))
check = sync["check"]


def remaining(deadline):
    seconds = deadline - time.monotonic()
    check(seconds > 0, "live relay timed out")
    return seconds


@contextmanager
def child(*args):
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def endpoint(process, deadline):
    # The producer waits for the real peer, so a probe connection would consume the session.
    line = b""
    while b"\n" not in line:
        ready, _, _ = select.select([process.stdout], [], [], remaining(deadline))
        check(ready, "producer startup timed out")
        chunk = os.read(process.stdout.fileno(), 64)
        check(chunk and len(line) + len(chunk) <= 64, "missing or invalid producer address")
        line += chunk
    address = line.decode("ascii").rstrip("\r\n")
    match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", address)
    check(match and int(match[1]) <= 65535, "expected a loopback producer")
    return address


def observe(producer, replica, source, peer, height, deadline):
    # Only the final hard link counts. The node can stage a temporary file much earlier.
    path = peer / f"{height}.json"
    while not path.exists():
        check(producer.poll() in (None, 0), "live producer failed")
        check(replica.poll() is None or path.exists(), f"replica exited before block {height}")
        time.sleep(min(0.01, remaining(deadline)))
    arrived = time.monotonic()
    if height == 1:
        check(producer.poll() is None and not (source / "2.json").exists(),
              "first block was not observed during live production")
    data = path.read_bytes()
    check(data == (source / path.name).read_bytes(), f"replica block {height} differs on arrival")
    block = sync["block"](peer, height)
    check(block["reward"] == 208_343_333, f"unexpected miner reward at height {height}")
    return arrived, data, block


def finish(process, name, deadline):
    try:
        output, log = process.communicate(timeout=remaining(deadline))
    except subprocess.TimeoutExpired:
        raise ValueError(f"{name} did not exit in time") from None
    check(process.returncode == 0, f"{name} exited with code {process.returncode}")
    return json.loads(output), log


def exercise(binary, root):
    source, peer = root / "producer", root / "replica"
    source.mkdir()
    peer.mkdir()
    deadline = time.monotonic() + 150
    with child(binary, "live", source) as producer:
        address = endpoint(producer, deadline)
        check(not (source / "1.json").exists(), "producer published before the peer connected")
        with child(binary, "sync", peer, address, "2") as replica:
            first_at, raw1, first = observe(producer, replica, source, peer, 1, deadline)
            second_at, raw2, second = observe(producer, replica, source, peer, 2, deadline)
            elapsed = second_at - first_at
            check(23 <= elapsed <= 27, f"replica arrival interval was {elapsed:.3f} seconds")
            sent, log = finish(producer, "producer", deadline)
            received, _ = finish(replica, "replica", deadline)
    published = sync["publication_interval"](log)
    check(sent == received, "producer and replica reported different final states")
    # Reopen both chains in fresh processes after both original file locks are released.
    for directory in (source, peer):
        check(sync["run"](binary, "status", directory, height=2) == sent,
              f"{directory.name} failed independent replay")
        for height, raw in enumerate((raw1, raw2), 1):
            check((directory / f"{height}.json").read_bytes() == raw,
                  f"{directory.name} block {height} changed after arrival")
    check(second["timestamp"] == first["timestamp"] + 25 == sent["timestamp"],
          "block timestamps were not 25 seconds apart")
    check(first["action"]["shield"]["amount"] == 4_999_990_000
          and second["action"]["unshield"]["amount"] == sent["transparent"]
          and first["reward"] + second["reward"] == sent["rewards"],
          "block payments disagree with the final state")
    print(f"PASS live loopback relay, producer interval {published / 1000:.3f} seconds, "
          f"replica file arrivals {elapsed:.3f} seconds apart")
    print(f"PASS block timestamps {first['timestamp']} and {second['timestamp']} differ by 25 seconds")
    print(f"PASS paid {sent['transparent']} sat, miner rewards {sent['rewards']} sat, "
          f"{sent['claims']} claim and {sent['nullifiers']} nullifiers")
    print(f"PASS both nodes independently replayed the same tip {sent['tip']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True, help="Compiled eq21d executable")
    args = parser.parse_args()
    binary = args.bin.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="eq21-live-") as scratch:
        exercise(binary, Path(scratch))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        sys.exit(f"FAIL {exc.strerror if isinstance(exc, OSError) else exc}")
