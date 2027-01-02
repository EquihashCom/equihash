#!/usr/bin/env python3
"""Resume the pinned Zebra archive with large sequential writes on IOPS-limited hosts."""
import fcntl
import os
from pathlib import Path
import stat
import time
import urllib.error
import urllib.request

NAME = "zebrad-state-testnet-v30-20261230.tar.zst"
URL = "https://snapshots.zfnd.org/testnet/20261230/" + NAME
SIZE = 25_951_819_480
CHUNK = 2 * 1024 * 1024


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("unexpected snapshot redirect")


def transfer(out, response, start, size):
    if (response.status != 206 or response.headers.get("Content-Range") !=
            f"bytes {start}-{size - 1}/{size}"
            or response.headers.get("Content-Length") != str(size - start)
            or response.headers.get("Content-Encoding", "identity") != "identity"):
        raise ValueError("refusing unconfirmed byte range")
    if os.fstat(out.fileno()).st_size != start:
        raise ValueError("local snapshot changed")
    left = size - start
    while left:
        count = min(CHUNK, left)
        data = response.read(count)
        if len(data) != count:
            raise EOFError("short read")
        if out.write(data) != count:
            raise OSError("short write")
        left -= count
    out.flush()
    os.fsync(out.fileno())
    if os.fstat(out.fileno()).st_size != size:
        raise ValueError("unexpected final file size")


def resume(path):
    opener = urllib.request.build_opener(Direct)
    flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "ab", buffering=0) as out:
        fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(out.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or not 0 < info.st_size <= SIZE):
            raise ValueError("expected an existing private partial download")
        for attempt in range(6):
            start = os.fstat(out.fileno()).st_size
            if start == SIZE:
                break
            print("Resuming verified range at byte", start, flush=True)
            request = urllib.request.Request(URL, headers={
                "Range": f"bytes={start}-", "Accept-Encoding": "identity"})
            try:
                with opener.open(request, timeout=60) as response:
                    transfer(out, response, start, SIZE)
                break
            except (EOFError, OSError):
                if attempt == 5:
                    raise
                time.sleep(10)
    # The caller must check the signed SHA-256 before promoting the partial file.


if __name__ == "__main__":
    resume(Path(NAME + ".partial"))
