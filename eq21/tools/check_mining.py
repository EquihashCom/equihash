"""Read-only check of selected Wolf source files and two synthetic NU8 fixtures.

This does not execute a checkout, test proof of work or verify a consensus block.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import sys

CHILD = "ab94883a3d72ee4c0c899d5bbd5c2db11152a04f"
PARENT = "7ac35e459b8e47e992ec6fe4638cb59fa2433ec3"
AUX = "wcash-zcash-aux/src/"
HELPER = "wcash-parent-template/src/"
VECTORS = "wcash-zcash-aux/test-vectors/nu8/"
CASES = ("nu8-v6-dual", "nu8-v6-wec-only")
SHARED = ("lib.rs", "commitment.rs", "merkle.rs")
CHILD_FILES = (
    *(AUX + name for name in SHARED),
    *(AUX + name for name in ("proof.rs", "parent_rules.rs", "header.rs", "coinbase.rs")),
    "wcash-zec-parent-nu8/src/lib.rs",
    "wcash-merge-miner/src/job.rs",
    "wcash-merge-miner/src/native.rs",
    "wcash-merge-miner/src/job/nu8_vectors.rs",
    "wcash-merge-miner/src/native/nu8_tests.rs",
    "zebra-consensus/src/block/check.rs",
    "zebra-consensus/src/checkpoint.rs",
    *(VECTORS + case + ext for case in CASES for ext in (".json", ".proof.hex")),
)
PARENT_FILES = (
    *(HELPER + name for name in SHARED),
    "zebra-rpc/src/methods/types/get_block_template.rs",
    "zebra-rpc/src/methods/types/get_block_template/parameters.rs",
    "zebra-rpc/src/methods/types/transaction.rs",
    "zebra-rpc/src/methods/tests/wcash_nu8.rs",
)
# SHA-256 over sorted file names and the binary SHA-256 of each selected file.
PINS = {
    CHILD: "80d13a6add63a49977bc8140e1bdb606328fc9b34742b37af63a306464424c12",
    PARENT: "beac402fd6030a7f3bfa6431df70e084b977d3a9dfee1a23a86d42bbd6ba85cc",
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read_files(root, names):
    require(root.is_dir(), f"missing directory {root}")
    files = {}
    for name in names:
        path = root
        for part in Path(name).parts:
            path = path / part
            require(not path.is_symlink(), f"unexpected symlink {path}")
        require(path.is_file(), f"missing regular file {path}")
        with path.open("rb") as src:
            data = src.read(1_048_577)
        require(0 < len(data) <= 1_048_576, f"invalid size for {path}")
        files[name] = data
    return files


def fingerprint(files):
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode("ascii") + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def check_helpers(child, parent):
    require(child[AUX + "commitment.rs"] == parent[HELPER + "commitment.rs"],
            "parent and child commitment implementations differ")
    require(child[AUX + "merkle.rs"].split(b"#[cfg(test)]")[0] ==
            parent[HELPER + "merkle.rs"].split(b"#[cfg(test)]")[0],
            "parent and child Merkle implementations differ")
    for key in ("WCASH_AUXILIARY_CHAIN_ID", "MERGED_MINING_MARKER", "MAX_PARENT_BRANCH_DEPTH",
                "MAX_AUTH_DATA_BRANCH_DEPTH", "MAX_AUXILIARY_BRANCH_DEPTH",
                "PARENT_PAYOUT_COMMITMENT_DOMAIN"):
        declarations = rb"(?m)^pub const " + key.encode("ascii") + rb":.*;$"
        left = re.findall(declarations, child[AUX + "lib.rs"])
        right = re.findall(declarations, parent[HELPER + "lib.rs"])
        require(len(left) == 1 and left == right, f"inconsistent {key}")


def digest(person, data=b""):
    return hashlib.blake2b(data, digest_size=32, person=person).digest()


def check_fixture(child, case):
    # These fixed-layout, single-transaction fixtures have empty Merkle paths.
    # Pin the files before using offsets. This is not a general wire parser.
    meta = json.loads(child[VECTORS + case + ".json"])
    proof = bytes.fromhex(child[VECTORS + case + ".proof.hex"].decode("ascii"))
    require(len(proof) == 1676 and proof[:6] == b"WCAZ\x02\x88", "unexpected proof layout")
    require(hashlib.sha256(proof).hexdigest() == meta["proof_sha256"], "wrong proof digest")
    tx, history, header = proof[6:142], proof[152:184], proof[189:]
    require(proof[142:152] + proof[184:189] == bytes(15), "expected empty paths at index zero")
    require(header[140:143] == bytes.fromhex("fd4005"), "invalid solution length prefix")
    require(struct.unpack_from("<III", tx) == (0x80000006, 0xD884B698, 0x42E13092),
            "expected NU8 V6 coinbase")
    script = tx[58:117]
    require(tx[57] == len(script) <= 100, "wrong script size")
    preimage = (b"Wcash/ZcashAuxPoW/leaf/v2\0" + struct.pack("<I", 0x57434153)
                + bytes.fromhex(meta["child_hash_le"]))
    leaf = hashlib.sha256(hashlib.sha256(preimage).digest()).digest()
    marker = bytes.fromhex("fabe6d6d")
    suffix = marker + leaf[::-1] + struct.pack("<II", 1, 7)
    require(script.count(marker) == 1 and script.endswith(suffix), "wrong child commitment")

    # ZIP 229 and ZIP 244. This fixture has one dummy input, one transparent
    # output and empty shielded bundles. Neither generalize nor accept other layouts.
    require(tx[20] == tx[121] == 1 and tx[132:] == bytes(4), "unexpected fixture bundles")
    transparent = digest(b"ZTxIdTranspaHash", digest(b"ZTxIdPrevoutHash", tx[21:57])
                         + digest(b"ZTxIdSequencHash", tx[117:121])
                         + digest(b"ZTxIdOutputsHash", tx[122:132]))
    txid = digest(b"ZcashTxHash_" + tx[8:12], digest(b"ZTxIdHeadersHash", tx[:20])
                  + transparent + digest(b"ZTxIdSaplingHash")
                  + digest(b"ZTxIdOrchardH_v6") + digest(b"ZTxIdIronwd_H_v6"))
    auth = digest(b"ZTxAuthHash_" + tx[8:12], digest(b"ZTxAuthTransHash", tx[57:117])
                  + digest(b"ZTxAuthSapliH_v6") + digest(b"ZTxAuthOrchaH_v6")
                  + digest(b"ZTxAuthIrnwdH_v6"))
    require(auth.hex() == meta["coinbase_auth_digest_le"], "wrong coinbase auth digest")
    require(header[36:68] == txid and txid.hex() == meta["coinbase_txid_le"],
            "wrong transaction root")
    require(header[68:100] == digest(b"ZcashBlockCommit", history + auth + bytes(32)),
            "wrong header commitment")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("child", type=Path)
    parser.add_argument("parent", type=Path)
    args = parser.parse_args()
    try:
        child = read_files(args.child, CHILD_FILES)
        parent = read_files(args.parent, PARENT_FILES)
        check_helpers(child, parent)
        for role, rev, files in (("child", CHILD, child), ("parent", PARENT, parent)):
            require(fingerprint(files) == PINS[rev], f"{role} files differ from pin {rev}")
        for case in CASES:
            check_fixture(child, case)
    except (OSError, ValueError, KeyError, TypeError, struct.error) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    print(f"PASS {len(child)} child and {len(parent)} parent files match pinned content")
    print("PASS shared helpers and both synthetic NU8 V6 commitment fixtures")
    print("Source checks only. The Rust tests exercise proof of work separately.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
