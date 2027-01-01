#!/usr/bin/env python3
"""Report EQ21 host capacity without creating state. Use only trusted local binaries."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import sys


GIB = 1 << 30
RUST = "1.93.1"
CORE = {"bitcoind": "daemon", "bitcoin-cli": "RPC client"}


def version(binary):
    """Query a local executable without passing credentials or Rustup configuration."""
    # Core 32.1 can initialize settings even during a version query.
    # Never point it at a real data directory or a user's config.
    name = Path(binary).name
    flags = ["-datadir=/", "-conf=/dev/null"] if name in CORE else []
    if name == "bitcoind":
        flags.append("-nosettings")
    try:
        result = subprocess.run(
            [binary, *flags, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
            env={"LC_ALL": "C", "PATH": os.defpath, "HOME": "/"}, cwd="/", timeout=5, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = result.stdout.decode("utf-8", "replace").splitlines()
    return lines[0][:160] if lines else None


def tools():
    versions = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version}
    for name in ("cc", "c++", "git", "cargo", "rustc"):
        exe = shutil.which(name)
        if name in ("cargo", "rustc"):
            # Never invoke a Rustup proxy. It can install a missing pinned toolchain.
            home = Path(os.environ.get("RUSTUP_HOME", Path.home() / ".rustup"))
            pinned = sorted((home / "toolchains").glob(f"{RUST}-*/bin/{name}"))
            proxy = shutil.which("rustup")
            if pinned:
                exe = pinned[0]
            elif exe and (Path(exe).resolve().name == "rustup" or
                          (proxy and os.path.samefile(proxy, exe))):
                exe = None
        versions[name] = version(exe) if exe else None
    return versions


def volume(path, minimum):
    if not path.is_dir():
        raise ValueError("Expected an existing directory")
    return {"device": path.stat().st_dev, "free_bytes": shutil.disk_usage(path).free,
            "minimum_bytes": minimum * GIB}


def inspect_host(args):
    errors = []
    core = volume(args.core_dir, args.min_core_gib)
    archive = volume(args.archive_dir, args.min_archive_gib)
    shared = core["device"] == archive["device"]
    if shared:
        free = min(core["free_bytes"], archive["free_bytes"])
        if free < core["minimum_bytes"] + archive["minimum_bytes"]:
            errors.append("insufficient combined free space on shared filesystem")
    else:
        for name, disk in (("core", core), ("archive", archive)):
            if disk["free_bytes"] < disk["minimum_bytes"]:
                errors.append(f"insufficient free space for {name}")

    versions = tools()
    if args.bin_dir is not None:
        for name, kind in CORE.items():
            line = version(args.bin_dir.resolve() / name)
            versions[name] = line
            if not re.fullmatch(rf"Bitcoin Core {kind} version v32\.1(?:\.0)?(?: {name})?", line or ""):
                errors.append(f"expected Bitcoin Core 32.1 {name}")
    pages = os.sysconf("SC_PHYS_PAGES")
    return {
        "os": platform.system(), "arch": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "memory_bytes": pages * os.sysconf("SC_PAGE_SIZE") if pages > 0 else None,
        "core": core, "archive": archive, "shared_filesystem": shared,
        "versions": versions, "rust_pin": RUST, "errors": errors,
    }


def gib(value):
    amount = int(value)
    if amount < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative GiB count")
    return amount


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "archive"):
        parser.add_argument(f"--{name}-dir", type=Path, required=True)
        parser.add_argument(f"--min-{name}-gib", type=gib, default=0)
    parser.add_argument("--bin-dir", type=Path, help="Check trusted bitcoind and bitcoin-cli 32.1")
    args = parser.parse_args(argv)
    try:
        report = inspect_host(args)
    except (ValueError, OSError, RuntimeError) as exc:
        report = {"errors": [str(exc)]}
    print(json.dumps(report, sort_keys=True))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
