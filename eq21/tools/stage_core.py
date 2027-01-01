#!/usr/bin/env python3
"""Stage a pinned walletless Bitcoin Core installation in a new private folder.

No network access, no service installation, no edits to existing node data.
"""

import argparse
import hashlib
import io
import json
from pathlib import Path
import platform
import shutil
import tarfile

# Bitcoin Core 32.1 SHA256SUMS, authenticated at preparation time.
PINS = {
    "x86_64-linux-gnu": "61545c17c3120fb7412f896d248b11993af04ec8817aad3649c55b2afb044963",
    "aarch64-linux-gnu": "7ed37c7373eb6aa3e3f72842596a1afeba1b223717033cade9842b25773e1922",
    "arm64-apple-darwin": "cd3dcdacb4ff861e862b2d7df4786ecef66472e2468dca1673a70dd761e064e7",
}
HOSTS = {("Linux", "x86_64"): "x86_64-linux-gnu",
         ("Linux", "aarch64"): "aarch64-linux-gnu",
         ("Darwin", "arm64"): "arm64-apple-darwin"}


def distribution(path):
    # Verify and extract the same immutable byte string. Never unpack symlinks,
    # archive-selected paths, or other release artifacts into the destination.
    with path.open("rb") as source:
        raw = source.read(128 * 2**20 + 1)
    digest = hashlib.sha256(raw).hexdigest()
    target = next((name for name, pin in PINS.items() if pin == digest), None)
    if target is None:
        raise ValueError("Expected a pinned Bitcoin Core 32.1 distribution")
    return target, digest, raw


def config(chain, port):
    if chain not in ("main", "regtest") or not 1 <= port <= 65535:
        raise ValueError("Invalid network or port")
    return f"""# Dedicated EQ21 history reader. Outbound Bitcoin sync requires explicit opt-in.
chain={chain}
server=1
disablewallet=1
assumevalid=0
prune=0
coinstatsindex=1
blocksonly=1
persistmempool=0
networkactive=0
listen=0
listenonion=0
discover=0
rest=0
rpcwhitelistdefault=1
rpcwhitelist=__cookie__:getblockchaininfo,getchainstates,getblockhash,getblock,getnetworkinfo,getindexinfo,gettxoutsetinfo
[{chain}]
rpcbind=127.0.0.1
rpcallowip=127.0.0.1
rpcport={port}
"""


def stage(tarball, root, chain, port):
    text = config(chain, port)
    target, sha, raw = distribution(tarball)
    if HOSTS.get((platform.system(), platform.machine())) != target:
        raise ValueError("Distribution does not match this host")
    root.mkdir(mode=0o700, exist_ok=False)
    (root / "bin").mkdir(mode=0o700)
    (root / "data").mkdir(mode=0o700)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for name in ("bitcoin-cli", "bitcoind"):
            member = archive.getmember("bitcoin-32.1/bin/" + name)
            if not member.isfile():
                raise ValueError("Expected a regular executable")
            dest = root / "bin" / name
            with archive.extractfile(member) as source, dest.open("xb") as out:
                shutil.copyfileobj(source, out)
            dest.chmod(0o700)
            files[name] = hashlib.sha256(dest.read_bytes()).hexdigest()
    conf = root / "data" / "bitcoin.conf"
    conf.write_text(text, encoding="ascii")
    conf.chmod(0o600)
    receipt = dict(version="32.1", target=target, distribution_sha256=sha,
                   executable_sha256=files, network=chain, port=port,
                   configuration_sha256=hashlib.sha256(text.encode("ascii")).hexdigest())
    (root / "receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tarball", required=True, type=Path)
    parser.add_argument("--root", type=Path, required=True, help="New directory on the Core volume")
    parser.add_argument("--chain", required=True, choices=("regtest", "main"))
    parser.add_argument("--rpcport", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(stage(args.tarball, args.root, args.chain, args.rpcport), sort_keys=True))


if __name__ == "__main__":
    main()
