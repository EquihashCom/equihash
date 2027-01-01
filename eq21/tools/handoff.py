#!/usr/bin/env python3
"""Mine A's claim, deliver the note to B and mine B's withdrawal back to A."""

import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time


live = runpy.run_path(str(Path(__file__).resolve().with_name("live.py")))
sync = live["sync"]
check = sync["check"]


def exercise(binary, root, save):
    a, b = root / "claimant", root / "receiver"
    a.mkdir()
    b.mkdir()
    deadline = time.monotonic() + 180
    with live["child"](binary, "claim", a) as claimant:
        address = live["endpoint"](claimant, deadline)
        check(not (a / "1.json").exists(), "A produced before B connected")
        with live["child"](binary, "redeem", b, address) as receiver:
            check(claimant.pid != receiver.pid, "same process")
            print("START distinct A and B processes with empty directories", flush=True)
            while not (b / "1.json").exists():
                for process in (claimant, receiver):
                    if process.poll() is not None:
                        raise ValueError(f"early exit {process.returncode}: {process.stderr.read(512)!r}")
                time.sleep(min(0.02, live["remaining"](deadline)))
            check(not (a / "2.json").exists() and not (b / "2.json").exists(),
                  "missed the intermediate shielded state")
            check((a / "1.json").read_bytes() == (b / "1.json").read_bytes(),
                  "B did not persist the claimed block")
            # Independently reopen B's public block in an isolated observer.
            observer = root / "observer"
            sync["run"](binary, "status", observer, height=0)
            (observer / "1.json").write_bytes((b / "1.json").read_bytes())
            mid = sync["run"](binary, "status", observer, height=1)
            print(f"PASS A mined the claim, B synchronized {mid['shielded']} shielded units "
                  f"at {mid['tip']}", flush=True)
            left, log_a = live["finish"](claimant, "A", deadline)
            right, log_b = live["finish"](receiver, "B", deadline)
    check(left == right, "tips or balances differ")
    # Only the process that mines the block publishes a timestamp.
    check(log_a.count(b"published ") == log_b.count(b"published ") == 1,
          "expected one mined block per node")
    interval = sync["publication_interval"](log_a + log_b)
    check(left["timestamp"] - mid["timestamp"] == 25, "wrong slot time")
    for height in (1, 2):
        name = f"{height}.json"
        data = (a / name).read_bytes()
        check(data == (b / name).read_bytes(), f"block {height} differs")
        block = json.loads(data)
        check(block["height"] == height and block["reward"] == 208_343_333, "bad block")
        check(("shield" if height == 1 else "unshield") in block["action"], "wrong action")
        print(f"PASS identical block {height} SHA-256 {hashlib.sha256(data).hexdigest()}")
    for node in (a, b):
        check(sync["run"](binary, "status", node, height=2) == left, "restart mismatch")
    print(f"PASS B mined the withdrawal, A accepted it, {interval / 1000:.3f} seconds "
          "between publications and 25 seconds between block timestamps")
    print("PASS both nodes replayed", json.dumps(left, sort_keys=True))
    check(sync["run"](binary, "rollback", b, 1, height=1) == mid, "rollback mismatch")
    with sync["serve"](binary, a) as endpoint:
        check(sync["run"](binary, "sync", b, endpoint, 2, height=2) == right,
              "B failed to resync the withdrawal")
    print("PASS B disconnected the withdrawal and recovered it from A")
    if save:
        save.mkdir()
        for name in ("1.json", "2.json"):
            with (save / name).open("xb") as output:
                output.write((a / name).read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--save-public", type=Path, help="New folder for two public regtest blocks")
    args = parser.parse_args()
    if args.save_public and args.save_public.exists():
        parser.error("choose a new output directory")
    with tempfile.TemporaryDirectory(prefix="eq21-handoff-") as tmp:
        exercise(args.bin.resolve(strict=True), Path(tmp), args.save_public)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        sys.exit(f"FAIL {exc}")
