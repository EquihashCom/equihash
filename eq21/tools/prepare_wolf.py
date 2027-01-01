"""Fetch or reuse pinned Wolf archives without executing checkout code.

Existing archive files and extracted source files are never replaced.
"""
import argparse
import hashlib
import io
from pathlib import Path
import ssl
import sys
import tarfile
import tempfile
import urllib.request

# The archive digest authenticates the entire compressed download before parsing.
PINS = {
    "child": (
        "ab94883a3d72ee4c0c899d5bbd5c2db11152a04f",
        "d51ada272d32817e3b9ea88d67796f67385a3509eea675eab43e4e75df7509c4",
    ),
    "parent": (
        "7ac35e459b8e47e992ec6fe4638cb59fa2433ec3",
        "6009916427474f34ec589fd71180182247fa9346426abce00bdb62ffe9ca1217",
    ),
}
MAX_BYTES = 24 * 1024 * 1024


def download(revision):
    context = ssl.create_default_context()
    # Some python.org macOS builds lack their private OpenSSL CA file.
    system_certs = Path("/etc/ssl/cert.pem")
    if not context.get_ca_certs() and system_certs.is_file():
        context.load_verify_locations(cafile=str(system_certs))
    url = f"https://codeload.github.com/w-cash/wolf/tar.gz/{revision}"
    with urllib.request.urlopen(url, context=context, timeout=60) as response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError(f"unexpected codeload response for {revision}")
        return response.read(MAX_BYTES + 1)


def archive_bytes(path, revision, expected, offline):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"expected regular archive file at {path}")
    cached = path.exists()
    if cached:
        with path.open("rb") as source:
            data = source.read(MAX_BYTES + 1)
    elif offline:
        raise ValueError(f"archive missing in offline mode: {path}")
    else:
        data = download(revision)
    if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"archive does not match SHA-256 pin for {revision}: {path}")
    if not cached:
        with path.open("xb") as out:
            out.write(data)
    return data


def prepare(root, role, revision, expected, offline):
    dest = root / f"wolf-{role}"
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        raise ValueError(f"expected source directory at {dest}")
    data = archive_bytes(root / f"{role}.tar.gz", revision, expected, offline)
    prefix = "wolf-" + revision
    existing = dest.exists()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = []
        for entry in archive:
            if entry.issym() or entry.islnk():
                continue
            parts = Path(entry.name).parts
            if (not parts or parts[0] != prefix or ".." in parts
                    or not (entry.isdir() or entry.isfile())):
                raise ValueError(f"unexpected member {entry.name}")
            if existing:
                path = dest.joinpath(*parts[1:])
                if path.is_symlink() or not path.resolve().is_relative_to(dest.resolve()):
                    raise ValueError(f"unexpected link at {path}")
                if entry.isdir():
                    if not path.is_dir():
                        raise ValueError(f"missing directory {path}")
                elif (not path.is_file() or path.stat().st_size != entry.size
                      or path.read_bytes() != archive.extractfile(entry).read()):
                    raise ValueError(f"source differs at {path}. Use a fresh --root")
            members.append(entry)
        if not existing:
            with tempfile.TemporaryDirectory(dir=root) as stage:
                archive.extractall(stage, members=members, filter="data")
                if dest.exists() or dest.is_symlink():
                    raise ValueError(f"destination appeared during extraction: {dest}")
                (Path(stage) / prefix).rename(dest)
    action = "checked existing" if existing else "extracted"
    print(f"PASS {role} {revision}  {action} regular files at {dest} (links skipped)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(".local"), help="cache and extraction root")
    parser.add_argument("--offline", action="store_true", help="only use cached tar.gz files")
    args = parser.parse_args()
    try:
        if not hasattr(tarfile, "data_filter"):
            raise ValueError("Python with tarfile data_filter support required (3.12+ or backport)")
        if args.root.is_symlink():
            raise ValueError(f"unexpected root symlink {args.root}")
        if not args.offline:
            args.root.mkdir(parents=True, exist_ok=True)
        for role, (revision, expected) in PINS.items():
            prepare(args.root, role, revision, expected, args.offline)
    except (OSError, ValueError, tarfile.TarError, RuntimeError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
